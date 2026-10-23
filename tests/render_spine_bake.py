"""离屏渲染烘焙面板与几何证据，不截用户桌面，不启动转换。"""
import os
os.environ['QT_QPA_PLATFORM']='offscreen'
import sys,json,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import main
from PyQt5.QtCore import Qt,QRect
from PyQt5.QtWidgets import QApplication
from PyQt5.QtGui import QFontDatabase
from config_manager import ConfigManager
from spine_bake_dialog import SpineBakeDialog
import ui_theme

app=QApplication([])
for name in ('msyh.ttc','msyhbd.ttc','segoeui.ttf'):
    font=Path(os.environ.get('SystemRoot','C:/Windows'))/'Fonts'/name
    if font.is_file():
        QFontDatabase.addApplicationFont(str(font))
assert QFontDatabase().families(), '离屏平台未加载字体，不能将空文字图片作为界面验收'
destination=Path(sys.argv[1])
destination.mkdir(parents=True,exist_ok=True)
results=[]
with tempfile.TemporaryDirectory(prefix='LumiBakeRender-') as directory:
    source=Path(directory)/'合成骨架 中文 空格.spine'
    source.touch()
    for scale in (1.0,1.5):
        ui_theme._scale_cache=scale
        ui_theme.set_theme_mode('light')
        dialog=SpineBakeDialog(ConfigManager(Path(directory)/('data'+str(scale))))
        dialog.setAttribute(Qt.WA_DontShowOnScreen)
        dialog.set_files([str(source)])
        dialog.resize(round(640*scale),round(620*scale))
        dialog.show()  # 仅 offscreen 平台的虚拟窗口，不生成桌面窗口。
        app.processEvents()
        for advanced in (False,True):
            dialog.advanced_toggle.setChecked(advanced)
            app.processEvents()
            filename=destination/f'bake-{scale}-{ "advanced" if advanced else "default"}.png'
            dialog.grab().save(str(filename))
            controls={}
            for name in ('add_btn','start_btn','cancel_btn','output_browse'):
                widget=getattr(dialog,name)
                rect=QRect(widget.mapTo(dialog,widget.rect().topLeft()),widget.size())
                controls[name]=dict(x=rect.x(),y=rect.y(),width=rect.width(),height=rect.height(),
                                    in_window=dialog.rect().contains(rect),font_width=widget.fontMetrics().horizontalAdvance(widget.text()))
            assert all(value['in_window'] for value in controls.values()),controls
            results.append(dict(scale=scale,advanced=advanced,width=dialog.width(),height=dialog.height(),controls=controls,file=str(filename)))
        dialog.job.close()
        dialog.hide()
        dialog.deleteLater()
        app.processEvents()
(destination/'geometry.json').write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(dict(passed=True,platform='offscreen',renders=len(results)),ensure_ascii=False))
