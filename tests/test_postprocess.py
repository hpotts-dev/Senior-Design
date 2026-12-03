import csv
import json
import math
from pathlib import Path
import tempfile
import unittest
import numpy as np
from beamdiag.postprocess import Capture, SavedImage, export_crop
from beamdiag.image_io import write_capture_image, read_image


class PostprocessTests(unittest.TestCase):
    def write(self,root,name,rows):
        with (root/name).open('w',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)

    def test_compact_invalid_and_pid(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            self.write(root,'centroids.csv',[dict(time_s=0,camera='near_field',centroid_x_px=4,centroid_y_px=8,delta_x_px=1,delta_y_px=2,status='ok'),dict(time_s=1,camera='near_field',centroid_x_px=90,centroid_y_px=80,delta_x_px=50,delta_y_px=60,status='saturation')])
            self.write(root,'pid.csv',[dict(time_s=0,approach_x_urad=2,approach_y_urad=3,output_x_normalized=.1,output_y_normalized=.2)])
            c=Capture(root);points=c.points('near_field','Displacement')
            self.assertEqual(points[0],(0,1,2));self.assertTrue(math.isnan(points[1][1]));self.assertEqual(c.pid()[0],(0,.1,.2))

    def test_legacy_hardware_validity_and_image_clock(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            self.write(root,'NF.csv',[dict(host_time_ns=1000000000,role='NF',valid='False',cx_px=4,cy_px=8,radius_x_px=2,radius_y_px=3,raw_file='raw/NF/1.tiff'),dict(host_time_ns=1200000000,role='NF',valid='True',cx_px=5,cy_px=9,radius_x_px=3,radius_y_px=4,raw_file='raw/NF/2.tiff')])
            c=Capture(root)
            self.assertTrue(math.isnan(c.points('near_field','Centroid')[0][1]))
            self.assertEqual(c.points('near_field','Beam radius')[1],(.2,3,4))
            self.assertTrue(math.isnan(c.points('near_field','Displacement')[1][1]))
            self.assertEqual(c.images[1].time,.2)

    def test_legacy_stream_load_and_invalid_samples(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'raw_data').mkdir();(root/'human_readable').mkdir();raw=root/'raw_data'
            (raw/'session.json').write_text(json.dumps({'started_host_ns':1000000000}))
            self.write(raw,'beam_data.csv',[dict(received_ns=1500000000,role='far_field',centroid_x=1,centroid_y=2,error_x_px=3,error_y_px=4,centroid_valid='True')])
            image=np.arange(12,dtype=np.uint16).reshape(3,4)
            with (raw/'frame.npy').open('wb') as f:np.save(f,image)
            self.write(raw,'frame_index.csv',[dict(path='frame.npy',role='far_field',received_ns=1500000000,byte_offset=0)])
            c=Capture(root);self.assertEqual(c.points('far_field','Displacement'),[(.5,3,4)]);np.testing.assert_array_equal(c.images[0].read(),image)

    def test_export_crop_preserves_native_values_and_sensor_origin(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);image=np.arange(100,dtype=np.uint16).reshape(10,10)
            meta=write_capture_image(root/'original.tiff',image,'Mono12',(2,3,6,5),{'sensor_origin':[100,200]})
            saved=SavedImage(root/'original.tiff','near_field',1.0,meta)
            result=export_crop(saved,root/'cropped.tiff',(1,1,3,2))
            np.testing.assert_array_equal(read_image(root/'cropped.tiff'),image[4:6,3:6])
            self.assertEqual(result['sensor_origin'],[103,204])
            self.assertEqual(read_image(root/'original.tiff').shape,(5,6))
            with self.assertRaises(ValueError):export_crop(saved,root/'original.tiff',(1,1,3,2))
            with self.assertRaises(ValueError):export_crop(saved,root/'cropped.tiff',(1,1,3,2))

    def test_truncated_validity_is_gap_and_nonobject_metadata_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'NF.csv').write_text('role,host_time_ns,cx_px,cy_px,valid\nNF,1000,3,4\n')
            c=Capture(root)
            self.assertTrue(math.isnan(c.points('near_field','Centroid')[0][1]))
            for malformed in ('null','[]'):
                (root/'session.json').write_text(malformed)
                with self.assertRaisesRegex(ValueError,'JSON object'):Capture(root)

    def test_indexed_format_from_configuration_and_malformed_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'session.json').write_text(json.dumps({'started_host_ns':0,'configuration':{'cameras':[{'role':'near_field','pixel_format':'Mono12'}]}}))
            self.write(root,'frame_index.csv',[dict(path='image.npy',role='near_field',received_ns=100,byte_offset=0)])
            (root/'image.npy.json').write_text('null')
            c=Capture(root)
            self.assertEqual(c.images[0].metadata['pixel_format'],'Mono12')
            self.assertTrue(any('JSON object' in warning for warning in c.warnings))


if __name__=='__main__':unittest.main()
