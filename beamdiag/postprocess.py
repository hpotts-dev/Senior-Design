"""Read-only capture loading, independent of camera hardware and Qt."""
from dataclasses import dataclass, field
from pathlib import Path
import csv
import json
import math
import re
import numpy as np
from .capture_layout import capture_paths
from .frame_io import load_saved_frame
from .image_io import read_image


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else math.nan
    except (ValueError, TypeError):
        return math.nan


def read_metadata(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path.name} must contain a JSON object')
    return value


@dataclass
class SavedImage:
    path: Path
    role: str
    time: float
    metadata: dict = field(default_factory=dict)
    index_row: dict | None = None
    raw: Path | None = None

    def read(self):
        return load_saved_frame(self.raw, self.index_row) if self.index_row else read_image(self.path)


class Capture:
    def __init__(self, path):
        self.root, self.raw, self.readable = capture_paths(path)
        self.metadata = {}
        self.tables = {}
        self.warnings = []
        meta = self.raw/'session.json'
        if meta.exists():
            self.metadata = read_metadata(meta)
        for f in sorted(self.root.rglob('*.csv')):
            try:
                with f.open(encoding='utf-8-sig', newline='') as stream:
                    self.tables[str(f.relative_to(self.root))] = list(csv.DictReader(stream))
            except (OSError, UnicodeError, csv.Error) as exc:
                self.warnings.append(f'{f.name}: {exc}')
        self.origin = number(self.metadata.get('started_host_ns'))
        if not math.isfinite(self.origin):
            stamps = [number(r.get('received_ns',r.get('host_time_ns'))) for rows in self.tables.values() for r in rows]
            self.origin = min((v for v in stamps if math.isfinite(v)), default=0)
            self.warnings.append('Missing session clock: elapsed time uses first available host timestamp.')
        self.images = self._images()

    def rows(self, name):
        matches = [(k, v) for k,v in self.tables.items() if Path(k).name == name]
        return min(matches, key=lambda item: len(item[0]))[1] if matches else []

    def elapsed(self, row):
        return number(row['time_s']) if 'time_s' in row else (number(row.get('received_ns',row.get('host_time_ns')))-self.origin)/1e9

    def points(self, role, metric):
        compact = self.rows('centroids.csv')
        rows = compact if compact and 'camera' in compact[0] else self.rows('beam_data.csv')
        keys = {'Displacement': ('delta_x_px','delta_y_px') if rows is compact else ('error_x_px','error_y_px'),
                'Centroid': ('centroid_x_px','centroid_y_px') if rows is compact else ('centroid_x','centroid_y'),
                'analysis_latency_ms':('centroid_ms','centroid_ms')}
        if not rows:
            rows=self.rows({'near_field':'NF.csv','far_field':'FF.csv','dark_field':'DF.csv'}[role])
            keys={'Centroid':('cx_px','cy_px'),'Displacement':('missing_reference_x','missing_reference_y'),
                  'Beam radius':('radius_x_px','radius_y_px'),'peak':('peak_dn','peak_dn'),
                  'flux':('signal_dn_sum','signal_dn_sum')}
        if metric not in keys:
            keys[metric] = (metric, metric)
        x,y = keys[metric]
        result=[]
        for row in rows:
            row_role={'NF':'near_field','FF':'far_field','DF':'dark_field'}.get(row.get('role'),row.get('role'))
            if row.get('camera',row_role) != role:
                continue
            t=self.elapsed(row)
            valid = (row.get('status') == 'ok' if 'camera' in row else
                     str(row.get('centroid_valid',row.get('valid','')) or '').lower() in ('true','1'))
            if math.isfinite(t):
                result.append((t,number(row.get(x)) if valid else math.nan,number(row.get(y)) if valid else math.nan))
        return sorted(result)

    def pid(self, angle=False):
        rows=self.rows('pid.csv')
        if rows:
            keys=('approach_x_urad','approach_y_urad') if angle else ('output_x_normalized','output_y_normalized')
        else:
            rows=self.rows('control.csv') if not angle else []
            keys=('x','y')
        return sorted((self.elapsed(r),number(r.get(keys[0])),number(r.get(keys[1]))) for r in rows if math.isfinite(self.elapsed(r)))

    def fft(self, role):
        groups={}
        for r in self.rows('average_fft.csv'):
            if r.get('camera') == role and math.isfinite(number(r.get('frequency_hz'))):
                groups.setdefault((r.get('start_s'),r.get('end_s')),[]).append(r)
        return [(f'{a}–{b} s',sorted((number(r.get('frequency_hz')),number(r.get('x_magnitude_px')),number(r.get('y_magnitude_px'))) for r in rows)) for (a,b),rows in groups.items()]

    def _images(self):
        result=[]
        for short,role in [('NF','near_field'),('FF','far_field'),('DF','dark_field')]:
            for r in self.rows(short+'.csv'):
                if not r.get('raw_file'):
                    continue
                target=(self.root/r['raw_file']).resolve()
                if target.is_relative_to(self.root):
                    result.append(SavedImage(target,role,self.elapsed(r),r))
        if result:
            return result
        indexed=self.rows('frame_index.csv')
        if indexed:
            configuration = self.metadata.get('configuration')
            cameras = configuration.get('cameras', []) if isinstance(configuration, dict) else []
            formats = {c.get('role'): c.get('pixel_format') for c in cameras
                       if isinstance(c, dict) and c.get('pixel_format')} if isinstance(cameras, list) else {}
            for r in indexed:
                if not r.get('path') or not r.get('role'):
                    self.warnings.append('Ignored incomplete frame index row.')
                    continue
                target=(self.raw/r['path']).resolve()
                if not target.is_relative_to(self.raw):
                    self.warnings.append('Ignored image index path outside capture.')
                    continue
                meta=dict(r)
                pixel_format = self.metadata.get('saved_image_pixel_format') or formats.get(r['role'])
                if pixel_format and not meta.get('pixel_format'):
                    meta['pixel_format'] = pixel_format
                side=target.with_suffix(target.suffix+'.json')
                if side.exists():
                    try:meta.update(read_metadata(side))
                    except (ValueError,OSError) as exc:self.warnings.append(f'{side.name}: {exc}')
                result.append(SavedImage(target,r['role'],self.elapsed(r),meta,r,self.raw))
            return result
        for f in sorted(self.root.rglob('*')):
            if f.suffix.lower() not in ('.png','.tif','.tiff') or '_display' in f.stem:
                continue
            role=next((p for p in f.parts if p in ('near_field','far_field','dark_field')),None)
            if role is None:
                continue
            meta={}
            side=f.with_suffix(f.suffix+'.json')
            if side.exists():
                try:
                    meta=read_metadata(side)
                except (ValueError,OSError) as exc:
                    self.warnings.append(f'{side.name}: {exc}')
            match=re.match(r'([\d.]+)s_',f.name)
            t=number(meta.get('time_s',match[1] if match else None))
            result.append(SavedImage(f,role,t,meta))
        return sorted(result,key=lambda i:(i.role,i.time if math.isfinite(i.time) else math.inf,i.path.name))

def export_crop(saved, destination, roi):
    """Write a new image without changing source pixels or recorded measurements."""
    from .image_io import write_capture_image
    destination=Path(destination)
    if destination.resolve() == saved.path.resolve():
        raise ValueError('Choose a new filename; source captures are read-only.')
    if destination.exists() or destination.with_suffix(destination.suffix+'.json').exists():
        raise ValueError('Choose a new filename; exports do not overwrite existing files.')
    image=saved.read()
    meta=dict(saved.metadata)
    # The next crop is relative to this saved image, not the original sensor.
    old=meta.get('sensor_origin',[number(meta.get('sensor_offset_x',0)),number(meta.get('sensor_offset_y',0))])
    meta.update(source_file=str(saved.path),parent_saved_roi=meta.get('saved_roi'),
                sensor_origin=[int(old[0]),int(old[1])],sensor_offset_x=int(old[0]),sensor_offset_y=int(old[1]),role=saved.role,time_s=saved.time)
    return write_capture_image(destination,image,meta.get('pixel_format','Mono8' if image.dtype==np.uint8 else 'Mono16'),roi,meta,
                               fixed_12bit=False)
