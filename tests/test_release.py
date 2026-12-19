import gc
import weakref
from unittest import SkipTest, TestCase

import gi

gi.require_version('Gdk', '4.0')
gi.require_version('Gtk', '4.0')
from gi.repository import Gdk, Gtk

# GTK 4.24 answers init_check() with True even when there is no display,
# and building a widget then crashes the whole run, so ask for one too.
if not Gtk.init_check() or Gdk.Display.get_default() is None:
    raise SkipTest('GTK cannot start here (no display)')

from pwctl.ui.volume import make_volume
from pwctl.ui.widgets import RowSync, release


class Row(Gtk.ListBoxRow):
    """The shape of a Mixer row: Python handlers on its own children."""

    def __init__(self, _obj=None):
        super().__init__()
        box = Gtk.Box()
        self.button = Gtk.ToggleButton()
        self.button.connect('toggled', self._on_toggled)
        self.area = Gtk.DrawingArea()
        self.area.set_draw_func(self._draw)
        click = Gtk.GestureClick()
        click.connect('pressed', lambda *_a: self._on_toggled(None))
        self.area.add_controller(click)
        self.vol = make_volume('classic', self._on_volume)
        for w in (self.button, self.area, self.vol.widget):
            box.append(w)
        self.set_child(box)

    def _on_toggled(self, _b):
        pass

    def _draw(self, *_a):
        pass

    def _on_volume(self, _v):
        pass


def collected(refs):
    gc.collect()
    gc.collect()
    return [r for r in refs if r() is not None]


class ReleaseTests(TestCase):
    def test_a_released_row_is_freed(self):
        listbox = Gtk.ListBox()
        row = Row()
        listbox.append(row)
        ref = weakref.ref(row)
        listbox.remove(row)
        release(row)
        del row
        self.assertEqual(collected([ref]), [])

    def test_rowsync_frees_the_rows_it_replaces(self):
        sync = RowSync(Gtk.ListBox())
        sync.sync([(1, None), (2, None)], Row)
        refs = [weakref.ref(r) for r in sync.rows.values()]
        sync.sync([(3, None)], Row)
        self.assertEqual(collected(refs), [])
        self.assertEqual(list(sync.rows), [3])
