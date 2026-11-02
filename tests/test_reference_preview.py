"""预览缓存的公开请求、预算、驱逐与后台解码行为。"""
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from PyQt5.QtCore import QBuffer, QIODevice
from PyQt5.QtGui import QColor, QImage, QImageReader
from PyQt5.QtWidgets import QApplication
from PyQt5.QtTest import QTest
from reference_preview import DetailCache, decode_preview

APP=QApplication.instance() or QApplication([])
APP.setQuitOnLastWindowClosed(False)


def png(color):
    image=QImage(1024,1024,QImage.Format_ARGB32)
    image.fill(QColor(color))
    buffer=QBuffer()
    buffer.open(QIODevice.WriteOnly)
    image.save(buffer,'PNG')
    return bytes(buffer.data())


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.assets={'red':png('red'),'blue':png('blue')}
        self.thumbs={key:decode_preview(data) for key,data in self.assets.items()}
        self.cache=DetailCache(self.assets.get,budget=1024*1024)

    def tearDown(self):
        self.cache.close()
        self.cache.task._pool.shutdown(wait=True)
        self.cache.deleteLater()
        APP.processEvents()

    def wait(self):
        deadline=time.monotonic()+5
        while self.cache.busy and time.monotonic()<deadline:
            QTest.qWait(10)
        self.assertFalse(self.cache.busy)

    def test_thin_sprite_preview_never_rounds_short_edge_to_zero(self):
        image=QImage(4096,4,QImage.Format_ARGB32)
        image.fill(QColor('blue'))
        buffer=QBuffer()
        buffer.open(QIODevice.WriteOnly)
        image.save(buffer,'PNG')
        preview=decode_preview(bytes(buffer.data()))
        self.assertEqual(preview.source_size,image.size())
        self.assertEqual((preview.image.width(),preview.image.height()),(128,1))
        self.assertEqual(preview.image.pixelColor(1,0),QColor('blue'))

    def test_budget_eviction_stops_churn_until_view_changes(self):
        for key in ('red','blue'):
            self.cache.image_for(key,512,self.thumbs[key])
            self.wait()
            self.assertEqual(self.cache.image_for(key,0,self.thumbs[key]).width(),512)
            self.assertLessEqual(self.cache.bytes_used,1024*1024)
        for _ in range(5):
            self.assertEqual(self.cache.image_for('red',512,self.thumbs['red']).width(),128)
        self.assertFalse(self.cache.busy)
        self.cache.new_view()
        self.cache.image_for('red',512,self.thumbs['red'])
        self.wait()
        self.assertEqual(self.cache.image_for('red',0,self.thumbs['red']).pixelColor(1,1),QColor('red'))
        self.assertEqual(self.cache.image_for('red',0,self.thumbs['red']).width(),512)

    def test_decode_is_off_ui_thread_and_new_view_replaces_inflight_request(self):
        entered=threading.Event()
        release=threading.Event()
        threads=[]
        read=QImageReader.read
        def blocked(reader):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2)
            return read(reader)
        try:
            with patch.object(QImageReader,'read',blocked):
                self.cache.image_for('red',512,self.thumbs['red'])
                QTest.qWait(60)
                self.assertTrue(entered.is_set())
                self.cache.new_view()
                self.cache.image_for('red',256,self.thumbs['red'])
                release.set()
                self.wait()
            self.assertNotIn(threading.get_ident(),threads)
            self.assertEqual(self.cache.image_for('red',0,self.thumbs['red']).width(),256)
        finally:
            release.set()

    def test_clear_discards_queued_and_inflight_pixels(self):
        self.cache.image_for('red',512,self.thumbs['red'])
        self.cache.image_for('blue',512,self.thumbs['blue'])
        QTest.qWait(10)
        self.cache.clear()
        self.cache.task._pool.shutdown(wait=True)
        APP.processEvents()
        self.assertFalse(self.cache.busy)
        self.assertEqual(self.cache.bytes_used,0)
        self.assertEqual(self.cache.image_for('red',0,self.thumbs['red']).width(),128)
