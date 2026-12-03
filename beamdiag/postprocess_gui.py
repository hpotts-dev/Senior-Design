"""Offline analytics using the live application's Qt style and line plots."""
from pathlib import Path
import math
import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets as W
from .display import preview_u8, resize_preview
from .plots import AxisPlot
from .postprocess import Capture, export_crop


class CsvModel(QtCore.QAbstractTableModel):
    def __init__(self, rows):
        super().__init__()
        self.rows=rows
        self.keys=list(rows[0]) if rows else []
    def rowCount(self,parent=QtCore.QModelIndex()): return len(self.rows)
    def columnCount(self,parent=QtCore.QModelIndex()): return len(self.keys)
    def data(self,index,role=QtCore.Qt.DisplayRole):
        if role==QtCore.Qt.DisplayRole and index.isValid(): return str(self.rows[index.row()].get(self.keys[index.column()],''))
    def headerData(self,section,orientation,role=QtCore.Qt.DisplayRole):
        if role==QtCore.Qt.DisplayRole:
            return self.keys[section] if orientation==QtCore.Qt.Horizontal else str(section+1)


class ImagePanel(W.QGroupBox):
    def __init__(self,role):
        super().__init__()
        self.role=role; self.images=[]; self.current=None
        v=W.QVBoxLayout(self)
        title=W.QLabel({'near_field':'NF','far_field':'FF','dark_field':'Dark Field'}[role]);title.setObjectName('cardTitle');v.addWidget(title)
        self.label=W.QLabel('No saved images');self.label.setAlignment(QtCore.Qt.AlignCenter)
        self.label.setMinimumSize(220,160);self.label.setStyleSheet('background:#080c12;color:white')
        v.addWidget(self.label,1)
        self.auto=W.QCheckBox('Auto contrast (view only)');self.auto.setChecked(True);v.addWidget(self.auto)
        self.floor=W.QCheckBox('Remove median floor (view only)');self.floor.setChecked(role!='dark_field');v.addWidget(self.floor)
        self.range=W.QLabel();v.addWidget(self.range)
        self.select=W.QComboBox();v.addWidget(self.select)
        self.info=W.QLabel();self.info.setWordWrap(True);v.addWidget(self.info)
        row=W.QHBoxLayout();self.roi=[]
        for name in ('X','Y','W','H'):
            row.addWidget(W.QLabel(name));spin=W.QSpinBox();spin.setRange(0,100000);row.addWidget(spin);self.roi.append(spin)
        v.addLayout(row)
        self.export=W.QPushButton('Export saved-image AOI…');v.addWidget(self.export)
        self.export.setToolTip('Crop only a new TIFF export. Existing capture and measurements stay unchanged.')
        self.select.currentIndexChanged.connect(self.show_image);self.auto.toggled.connect(self.render);self.floor.toggled.connect(self.render)
        self.export.clicked.connect(self.save_crop)

    def set_images(self,images):
        self.images=images;self.current=None;self.select.blockSignals(True);self.select.clear()
        self.select.addItems([f'{i.time:.6f} s — {i.path.name}' if math.isfinite(i.time) else i.path.name for i in images])
        self.select.blockSignals(False);self.show_image(0 if images else -1)

    def show_image(self,index):
        self.current=None;self.export.setEnabled(False)
        if index<0 or index>=len(self.images):self.label.clear();self.label.setText('No saved images');return
        try:
            self.current=self.images[index].read()
            if self.current.ndim!=2:raise ValueError('Only monochrome saved images are supported')
            h,w=self.current.shape
            for spin,limit,value in zip(self.roi,(w-1,h-1,w,h),(0,0,w,h)):
                spin.setMaximum(limit);spin.setValue(value)
            self.info.setText(f'{w} × {h}, {self.current.dtype}. Image timestamp shown above; frames are asynchronous.')
            self.export.setEnabled(True);self.render()
        except (OSError,ValueError,KeyError) as exc:self.label.clear();self.label.setText(str(exc));self.info.setText('Image unavailable')

    def render(self,*_):
        if self.current is None:return
        image=self.current
        if self.floor.isChecked():image=np.maximum(image.astype(np.float32)-np.median(image),0).astype(image.dtype)
        item=self.images[self.select.currentIndex()]
        fmt=item.metadata.get('pixel_format','Mono8' if image.dtype==np.uint8 else 'Mono16')
        if fmt not in ('Mono8','Mono12','Mono16'):fmt='Mono16'
        preview,white=preview_u8(image,fmt,self.auto.isChecked())
        w=max(1,self.label.width());h=max(1,self.label.height());scale=min(w/image.shape[1],h/image.shape[0])
        preview=resize_preview(preview,max(1,int(image.shape[1]*scale)),max(1,int(image.shape[0]*scale)))
        q=QtGui.QImage(preview.data,preview.shape[1],preview.shape[0],preview.strides[0],QtGui.QImage.Format_Grayscale8).copy()
        self.label.setPixmap(QtGui.QPixmap.fromImage(q));self.range.setText(f'View white level: {white:g} DN (after optional floor removal)')

    def resizeEvent(self,event):super().resizeEvent(event);self.render()

    def save_crop(self):
        item=self.images[self.select.currentIndex()]
        path,_=W.QFileDialog.getSaveFileName(self,'Save new uncompressed TIFF',str(item.path.with_name(item.path.stem+'_crop.tiff')),'TIFF (*.tiff)')
        if not path:return
        try:
            export_crop(item,path,tuple(v.value() for v in self.roi))
            W.QMessageBox.information(self,'Saved','Uncompressed native pixels and crop metadata saved. Source capture unchanged.')
        except (OSError,ValueError,KeyError) as exc:W.QMessageBox.warning(self,'Export failed',str(exc))


class PostprocessWindow(W.QMainWindow):
    def __init__(self,path=None):
        super().__init__();self.capture=None;self.setWindowTitle('Three-camera beam diagnostics — POST-PROCESSING');self.resize(1450,950)
        root=W.QWidget();self.setCentralWidget(root);v=W.QVBoxLayout(root)
        bar=W.QHBoxLayout();open_=W.QPushButton('Open capture…');bar.addWidget(open_);self.notice=W.QLabel('Choose a capture folder');self.notice.setWordWrap(True);bar.addWidget(self.notice,1);v.addLayout(bar)
        open_.clicked.connect(self.choose)
        self.tabs=W.QTabWidget();v.addWidget(self.tabs)
        analytics=W.QWidget();av=W.QVBoxLayout(analytics);self.tabs.addTab(analytics,'Beam Alignment')
        options=W.QHBoxLayout();self.metric_select=W.QComboBox();self.metric_select.addItems(['Displacement','Centroid','Beam radius','flux','peak','saturated_fraction','analysis_latency_ms']);options.addWidget(self.metric_select)
        self.start=W.QDoubleSpinBox();self.end=W.QDoubleSpinBox()
        for label,spin in [('Start (s)',self.start),('End (s)',self.end)]:options.addWidget(W.QLabel(label));spin.setRange(-1e9,1e9);spin.setDecimals(6);spin.setKeyboardTracking(False);options.addWidget(spin);spin.valueChanged.connect(self.refresh)
        av.addLayout(options);self.metric_select.currentTextChanged.connect(self.refresh)
        plots=W.QHBoxLayout();self.plots={}
        for role,title in [('near_field','NF'),('far_field','FF')]:
            group=W.QGroupBox();layout=W.QVBoxLayout(group);label=W.QLabel(title);label.setObjectName('cardTitle');layout.addWidget(label);plot=AxisPlot('Time (s)','Displacement (px)',signed=True);layout.addWidget(plot);plots.addWidget(group);self.plots[role]=plot
        av.addLayout(plots,1)
        for plot in self.plots.values():
            plot.setMinimumHeight(240)
        self.stats=W.QLabel();av.addWidget(self.stats)
        images=W.QHBoxLayout();self.panels={r:ImagePanel(r) for r in ('near_field','far_field','dark_field')}
        for panel in self.panels.values():images.addWidget(panel)
        av.addLayout(images,2)
        feedback=W.QWidget();fv=W.QVBoxLayout(feedback);self.pid_plot=AxisPlot('Time (s)','Output (normalized)',True);self.angle_plot=AxisPlot('Time (s)','Pointing angle (µrad)',True);fv.addWidget(self.pid_plot);fv.addWidget(self.angle_plot);self.tabs.addTab(feedback,'Nominal PID')
        fft=W.QWidget();fl=W.QVBoxLayout(fft);self.fft_select=W.QComboBox();fl.addWidget(self.fft_select);self.fft_plot=AxisPlot('Frequency (Hz)','Magnitude (px)');fl.addWidget(self.fft_plot);self.fft_select.currentIndexChanged.connect(self.show_fft);self.tabs.addTab(fft,'Spectra')
        tables=W.QWidget();tl=W.QVBoxLayout(tables);self.table_select=W.QComboBox();tl.addWidget(self.table_select);self.table=W.QTableView();tl.addWidget(self.table);self.table_select.currentTextChanged.connect(self.show_table);self.tabs.addTab(tables,'All recorded tables')
        self.details=W.QPlainTextEdit();self.details.setReadOnly(True);self.tabs.addTab(self.details,'Session and notices')
        if path:self.load(path)

    def choose(self):
        path=W.QFileDialog.getExistingDirectory(self,'Choose a capture session')
        if path:self.load(path)

    def load(self,path):
        import json
        try:
            capture=Capture(path)
        except (OSError,ValueError,KeyError) as exc:W.QMessageBox.warning(self,'Cannot open capture',str(exc));return
        self.capture=capture;self.notice.setText(str(capture.root))
        if capture.rows('NF.csv') or capture.rows('FF.csv'):
            self.metric_select.setCurrentText('Centroid')
        self.details.setPlainText(json.dumps(capture.metadata,indent=2)+'\n\n'+'\n'.join(capture.warnings)+'\n\nMissing fields are unavailable, never reconstructed. Invalid measurements appear as gaps. Image selection uses saved timestamps, not hardware synchronization. All CSV records remain accessible in the table tab.')
        self.table_select.clear();self.table_select.addItems(list(capture.tables))
        for role,panel in self.panels.items():panel.set_images([i for i in capture.images if i.role==role])
        times=[p[0] for r in self.plots for p in capture.points(r,'Centroid')]
        self.start.blockSignals(True);self.end.blockSignals(True);self.start.setValue(min(times,default=0));self.end.setValue(max(times,default=1));self.start.blockSignals(False);self.end.blockSignals(False)
        self.fft_select.clear();self.spectra=[]
        for role in self.plots:
            for label,points in capture.fft(role):self.spectra.append(points);self.fft_select.addItem(f'{role}: {label}')
        self.show_fft(0);self.refresh()

    def refresh(self,*_):
        if self.capture is None:return
        lo,hi=self.start.value(),self.end.value();metric=self.metric_select.currentText();summaries=[]
        units={'Displacement':'px','Centroid':'px','Beam radius':'px','flux':'DN sum','peak':'DN','saturated_fraction':'fraction','analysis_latency_ms':'ms'}
        for role,plot in self.plots.items():
            points=[p for p in self.capture.points(role,metric) if lo<=p[0]<=hi];plot.vertical=f'{metric} ({units[metric]})';plot.set_points(points)
            valid=[p for p in points if math.isfinite(p[1]) and math.isfinite(p[2])];summaries.append(f'{role}: {len(valid)}/{len(points)} valid samples')
        legend='Red = X, blue = Y.' if metric in ('Displacement','Centroid','Beam radius') else 'Scalar metric: both colored traces show the same recorded value.'
        self.stats.setText('    '.join(summaries)+'    '+legend+' Unavailable/invalid values appear as gaps.')
        self.pid_plot.set_points([p for p in self.capture.pid() if lo<=p[0]<=hi]);self.angle_plot.set_points([p for p in self.capture.pid(True) if lo<=p[0]<=hi])

    def show_fft(self,index):
        self.fft_plot.set_points(self.spectra[index] if hasattr(self,'spectra') and 0<=index<len(self.spectra) else [])

    def show_table(self,name):
        if self.capture:self.table.setModel(CsvModel(self.capture.tables.get(name,[])))

