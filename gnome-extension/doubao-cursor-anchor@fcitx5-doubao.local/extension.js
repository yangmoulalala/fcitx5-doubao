import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const DBUS_IFACE = `
<node>
  <interface name="org.fcitx.DoubaoCursor">
    <method name="GetPointer">
      <arg type="i" direction="out" name="x"/>
      <arg type="i" direction="out" name="y"/>
      <arg type="i" direction="out" name="mon_x"/>
      <arg type="i" direction="out" name="mon_y"/>
      <arg type="i" direction="out" name="mon_w"/>
      <arg type="i" direction="out" name="mon_h"/>
    </method>
    <method name="PositionAssistWindow">
      <arg type="b" direction="out" name="ok"/>
    </method>
  </interface>
</node>`;

export default class DoubaoCursorAnchorExtension extends Extension {
    enable() {
        this._dbusImpl = Gio.DBusExportedObject.wrapJSObject(DBUS_IFACE, this);
        this._dbusImpl.export(Gio.DBus.session, '/org/fcitx/DoubaoCursor');
        this._ownerId = Gio.bus_own_name(
            Gio.BusType.SESSION,
            'org.fcitx.DoubaoCursor',
            Gio.BusNameOwnerFlags.NONE,
            null,
            null,
            null,
        );
        this._winCreatedId = global.display.connect(
            'window-created',
            (_display, win) => this._onWindowCreated(win),
        );
    }

    disable() {
        if (this._winCreatedId) {
            global.display.disconnect(this._winCreatedId);
            this._winCreatedId = 0;
        }
        if (this._ownerId) {
            Gio.bus_unown_name(this._ownerId);
            this._ownerId = 0;
        }
        if (this._dbusImpl) {
            this._dbusImpl.unexport();
            this._dbusImpl = null;
        }
    }

    _isAssistWindow(win) {
        if (!win)
            return false;
        const appId = win.get_gtk_application_id?.() || '';
        const title = win.get_title?.() || '';
        return appId === 'org.fcitx.Fcitx5.DoubaoAssist' || title === '豆包快捷助手';
    }

    _getPointerAndWorkArea() {
        const [px, py] = global.get_pointer();
        let monIdx = Main.layoutManager.primaryIndex;
        const monitors = Main.layoutManager.monitors || [];
        for (let i = 0; i < monitors.length; i++) {
            const m = monitors[i];
            if (px >= m.x && px < m.x + m.width && py >= m.y && py < m.y + m.height) {
                monIdx = i;
                break;
            }
        }
        const wa = Main.layoutManager.getWorkAreaForMonitor(monIdx);
        return {px, py, wa};
    }

    _placeWindowNearPointer(win) {
        if (!win)
            return false;
        try {
            const {px, py, wa} = this._getPointerAndWorkArea();
            const rect = win.get_frame_rect();
            const w = rect.width > 100 ? rect.width : 460;
            const h = rect.height > 100 ? rect.height : 540;
            const offset = 14;
            const pad = 12;

            let tx = px + offset;
            if (tx + w > wa.x + wa.width - pad)
                tx = px - w - offset;
            tx = Math.max(wa.x + pad, Math.min(wa.x + wa.width - w - pad, tx));

            let ty = py + offset;
            if (ty + h > wa.y + wa.height - pad)
                ty = py - h - offset;
            ty = Math.max(wa.y + pad, Math.min(wa.y + wa.height - h - pad, ty));

            win.move_frame(true, Math.round(tx), Math.round(ty));
            return true;
        } catch (_e) {
            return false;
        }
    }

    _onWindowCreated(win) {
        if (!win)
            return;
        const attach = () => {
            const actor = win.get_compositor_private();
            if (!actor)
                return;
            const sigId = actor.connect('first-frame', () => {
                actor.disconnect(sigId);
                if (this._isAssistWindow(win)) {
                    this._placeWindowNearPointer(win);
                    GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
                        this._placeWindowNearPointer(win);
                        return GLib.SOURCE_REMOVE;
                    });
                }
            });
        };
        if (win.get_compositor_private()) {
            attach();
        } else {
            GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
                attach();
                return GLib.SOURCE_REMOVE;
            });
        }
    }

    GetPointer() {
        const {px, py, wa} = this._getPointerAndWorkArea();
        return [px, py, wa.x, wa.y, wa.width, wa.height];
    }

    PositionAssistWindow() {
        for (const actor of global.get_window_actors()) {
            const win = actor.meta_window;
            if (this._isAssistWindow(win))
                return this._placeWindowNearPointer(win);
        }
        return false;
    }
}
