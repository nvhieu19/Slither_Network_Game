"""Tests for Server GUI admin CRUD, DB table viewer, and live server helpers."""
import logging
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest

from common.config import SKINS
from server.app import GameServer
from server.database import Database
from server.gui import (
    EVENT_FILTER_KEY_TO_LABEL,
    ServerControlApp,
    classify_log_tag,
    event_matches_filter,
)
from tests.test_network import Wire


class ServerAdminDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(path=Path(self.tmp.name) / "admin_test.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_admin_create_update_delete_and_cascade(self):
        created = self.db.admin_create_user(
            username="Admin_One",
            password="StrongPassword1",
            display_name="Người chơi 1",
            skin_color=SKINS[2],
            highest_score=150,
        )
        self.assertEqual(created["username"], "admin_one")
        self.assertEqual(created["display_name"], "Người chơi 1")
        self.assertEqual(created["skin_color"], SKINS[2])
        self.assertEqual(created["highest_score"], 150)

        # Login must work with PBKDF2-hashed password
        logged_in = self.db.login("admin_one", "StrongPassword1")
        self.assertEqual(logged_in["id"], created["id"])

        # Update without password change preserves password
        updated = self.db.admin_update_user(
            created["id"],
            username="admin_renamed",
            display_name="Tên Mới",
            skin_color=SKINS[4],
            highest_score=420,
            new_password="",
        )
        self.assertEqual(updated["username"], "admin_renamed")
        self.assertEqual(updated["display_name"], "Tên Mới")
        self.assertEqual(updated["skin_color"], SKINS[4])
        self.assertEqual(updated["highest_score"], 420)
        self.assertEqual(self.db.login("admin_renamed", "StrongPassword1")["id"], created["id"])

        # Update with new password
        self.db.admin_update_user(created["id"], new_password="NewPassword999")
        with self.assertRaises(ValueError):
            self.db.login("admin_renamed", "StrongPassword1")
        self.assertEqual(self.db.login("admin_renamed", "NewPassword999")["id"], created["id"])

        # Create dependent room + match_history (also with second user playing in owner's room)
        other = self.db.admin_create_user("other_user", "OtherPass123", "Khác")
        self.db.create_room("room00000001", "Phòng Test", created["id"], 6)
        event1 = {"run_id": "1" * 32, "score": 50, "final_score": 40, "max_length": 40, "duration": 12.0, "reason": "wall"}
        event2 = {"run_id": "2" * 32, "score": 25, "final_score": 20, "max_length": 25, "duration": 8.0, "reason": "body"}
        self.db.save_match(created["id"], "room00000001", event1)
        self.db.save_match(other["id"], "room00000001", event2)

        impact = self.db.get_user_delete_impact(created["id"])
        self.assertEqual(impact["rooms"], 1)
        self.assertEqual(impact["matches"], 2)

        result = self.db.admin_delete_user(created["id"])
        self.assertEqual(result["deleted_rooms"], 1)
        self.assertEqual(result["deleted_matches"], 2)
        self.assertIsNone(self.db.profile(created["id"]))
        # Other user still exists cleanly
        self.assertIsNotNone(self.db.profile(other["id"]))

    def test_admin_validation_and_duplicates(self):
        u1 = self.db.admin_create_user("user_alpha", "password123", "Alpha")
        u2 = self.db.admin_create_user("user_beta", "password123", "Beta")

        with self.assertRaises(ValueError):
            self.db.admin_create_user("user_alpha", "password123", "Dup")
        with self.assertRaises(ValueError):
            self.db.admin_create_user("ab", "password123", "ShortName")
        with self.assertRaises(ValueError):
            self.db.admin_create_user("valid_user", "short", "ShortPw")
        with self.assertRaises(ValueError):
            self.db.admin_create_user("valid_user", "password123", "BadScore", highest_score=-5)
        with self.assertRaises(ValueError):
            self.db.admin_update_user(u2["id"], username=u1["username"])

    def test_table_viewer_lists_and_reads_all_tables_safely(self):
        user = self.db.admin_create_user("viewer_user", "password123", "Viewer")
        self.db.create_room("roomviewer01", "Viewer Room", user["id"], 4)
        self.db.save_match(
            user["id"],
            "roomviewer01",
            {"run_id": "9" * 32, "score": 77, "final_score": 70, "max_length": 55, "duration": 15.2, "reason": "wall"},
        )

        tables = dict(self.db.list_tables())
        self.assertIn("users", tables)
        self.assertIn("rooms", tables)
        self.assertIn("match_history", tables)
        self.assertEqual(tables["users"], 1)
        self.assertEqual(tables["rooms"], 1)
        self.assertEqual(tables["match_history"], 1)

        cols, rows = self.db.read_table("users")
        self.assertIn("password_hash", cols)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][cols.index("username")], "viewer_user")

        # Reject invalid / injected table names
        with self.assertRaises(ValueError):
            self.db.read_table("users; DROP TABLE users;--")


class ServerAdminLiveAndGuiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "live_admin.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_kick_user_id_revokes_resume_token_and_syncs_online_user(self):
        db = Database(path=self.db_path)
        server = GameServer(db, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.assertTrue(server.ready.wait(3))
        clients = []
        try:
            c = Wire(server.port)
            clients.append(c)
            c.send("REGISTER", username="live_player", password="password123", name="Live One")
            auth = c.until("AUTH_OK")
            c.until("LOBBY")
            uid = auth["user"]["id"]
            token = auth["token"]

            updated = db.admin_update_user(uid, display_name="Live Updated", highest_score=999)
            self.assertTrue(server.sync_online_user(updated))
            lobby = c.until("LOBBY")
            self.assertEqual(lobby["user"]["display_name"], "Live Updated")
            self.assertEqual(lobby["user"]["highest_score"], 999)

            snap = server.online_snapshot()
            self.assertEqual(snap["online_count"], 1)
            self.assertIn(uid, snap["online_ids"])

            # Kick with revoke_token=True (used when deleting user)
            self.assertTrue(server.kick_user_id(uid, revoke_token=True))
            end = time.monotonic() + 2
            while server.users and time.monotonic() < end:
                time.sleep(0.01)

            c2 = Wire(server.port)
            clients.append(c2)
            c2.send("RESUME", token=token)
            c2.until("AUTH_EXPIRED")
        finally:
            for cli in clients:
                cli.close()
            server.shutdown()
            thread.join(3)

    def test_gui_smoke_lifecycle_log_players_and_db_viewer(self):
        root = tk.Tk()
        root.withdraw()
        app = ServerControlApp(
            root,
            port=0,
            db_mode="sqlite",
            db_path=str(self.db_path),
            auto_start=False,
        )
        try:
            self.assertEqual(app.var_host.get(), "0.0.0.0")
            app.start_server()
            self.assertTrue(app.server.ready.wait(3))

            # Connect a real client to generate logs & DB rows
            client = Wire(app.server.port)
            try:
                client.send("REGISTER", username="gui_tester", password="password123", name="GUI Tester")
                client.until("AUTH_OK")
                client.until("LOBBY")
                client.send("CREATE_ROOM", name="GUI Room", capacity=4, bots=1)
                client.until("ROOM_STATE")

                # Drain log queue and verify CMD log captured server messages
                root.update()
                app._poll_log_queue()
                log_content = app.log_text.get("1.0", "end")
                self.assertIn("LISTEN", log_content)
                self.assertIn("AUTH REGISTER user=gui_tester", log_content)

                # Test interactive console commands
                app._run_console_command("status")
                app._run_console_command("players")
                log_after_cmd = app.log_text.get("1.0", "end")
                self.assertIn("gui_tester", log_after_cmd)

                # Refresh Players tab & DB Viewer tab
                app.refresh_players()
                self.assertEqual(len(app.players_tree.get_children()), 1)

                app.refresh_db_tables(select_default=True)
                self.assertIn("users", app.tables_tree.get_children())
                self.assertIn("rooms", app.tables_tree.get_children())
                self.assertIn("match_history", app.tables_tree.get_children())

                app._load_table_data("rooms")
                self.assertEqual(len(app.db_tree.get_children()), 1)

            # Busy port check must catch an already-running GameServer on the same port
                with self.assertRaises(OSError):
                    ServerControlApp._check_port_available("0.0.0.0", app.server.port)
            finally:
                client.close()
        finally:
            app.closing = True
            app._cancel_polls()
            if app.server:
                app.server.shutdown()
            if app.server_thread:
                app.server_thread.join(3)
            try:
                logging.getLogger().removeHandler(app.log_handler)
            except Exception:
                pass
            root.destroy()

    def test_event_viewer_filter_presets_and_gui_dropdown(self):
        # Pure classification + filter matching checks
        self.assertEqual(classify_log_tag(logging.CRITICAL, "Fatal crash"), "CRITICAL")
        self.assertEqual(classify_log_tag(logging.ERROR, "Server exited unexpectedly"), "CRITICAL")
        self.assertEqual(classify_log_tag(logging.ERROR, "Port 0.0.0.0:5555 already in use"), "ERROR")
        self.assertEqual(classify_log_tag(logging.WARNING, "CLIENT_ERROR type=LOGIN error=Sai mật khẩu"), "WARNING")

        self.assertTrue(event_matches_filter("ALL_ERRORS", "CRITICAL", "Server exited unexpectedly"))
        self.assertTrue(event_matches_filter("ALL_ERRORS", "ERROR", "Port 0.0.0.0:5555 already in use"))
        self.assertTrue(event_matches_filter("ALL_ERRORS", "WARNING", "CLIENT_ERROR type=LOGIN"))
        self.assertFalse(event_matches_filter("ALL_ERRORS", "INFO", "LISTEN 0.0.0.0:5555"))

        self.assertTrue(event_matches_filter("ERR_DB", "ERROR", "Database write failed (attempt 1)"))
        self.assertFalse(event_matches_filter("ERR_DB", "INFO", "DATABASE connected: SQLite"))
        self.assertTrue(event_matches_filter("ERR_NETWORK", "ERROR", "Port 0.0.0.0:5555 already in use"))
        self.assertTrue(event_matches_filter("ERR_AUTH_CLIENT", "WARNING", "CLIENT_ERROR type=LOGIN error=Sai mật khẩu"))
        self.assertTrue(event_matches_filter("ERR_ENGINE", "ERROR", "Simulation tick failed"))
        self.assertFalse(event_matches_filter("ALL", "STATUS", "2026 INFO STATUS connections=0", hide_status=True))

        # Live Tkinter GUI dropdown behavior check
        root = tk.Tk()
        root.withdraw()
        app = ServerControlApp(
            root,
            port=0,
            db_mode="sqlite",
            db_path=str(self.db_path),
            auto_start=False,
        )
        try:
            # Free-text log search must be removed, checkboxes kept, dropdown added
            self.assertFalse(hasattr(app, "var_log_search"))
            self.assertTrue(hasattr(app, "var_hide_status"))
            self.assertTrue(hasattr(app, "var_autoscroll"))
            self.assertEqual(str(app.combo_event_filter.cget("state")), "readonly")

            # Switch to "Tất cả các lỗi" while no errors exist -> shows empty hint
            app.var_event_filter.set(EVENT_FILTER_KEY_TO_LABEL["ALL_ERRORS"])
            app._rerender_log()
            self.assertTrue(app._log_showing_empty_hint)

            # Emit representative events across categories
            app.log_queue.put((logging.INFO, "2026-12-16 INFO STATUS connections=0"))
            app.log_queue.put((logging.ERROR, "2026-12-16 ERROR Database write failed (attempt 1)"))
            app.log_queue.put((logging.ERROR, "2026-12-16 ERROR Port 0.0.0.0:5555 already in use"))
            app.log_queue.put((logging.WARNING, "2026-12-16 WARNING CLIENT_ERROR addr=('127.0.0.1', 9) type=LOGIN error=Sai mật khẩu"))
            app.log_queue.put((logging.ERROR, "2026-12-16 ERROR Server exited unexpectedly"))
            app._poll_log_queue()
            root.update()

            self.assertFalse(app._log_showing_empty_hint)
            all_err_text = app.log_text.get("1.0", "end")
            self.assertIn("Database write failed", all_err_text)
            self.assertIn("Port 0.0.0.0:5555 already in use", all_err_text)
            self.assertIn("CLIENT_ERROR", all_err_text)
            self.assertIn("Server exited unexpectedly", all_err_text)
            self.assertNotIn("STATUS connections=0", all_err_text)
            self.assertIn("1 nghiêm trọng", app.event_summary_var.get())
            self.assertIn("2 lỗi", app.event_summary_var.get())
            self.assertIn("1 cảnh báo", app.event_summary_var.get())

            # Filter strictly by Database errors
            app.var_event_filter.set(EVENT_FILTER_KEY_TO_LABEL["ERR_DB"])
            app._rerender_log()
            db_text = app.log_text.get("1.0", "end")
            self.assertIn("Database write failed", db_text)
            self.assertNotIn("Port 0.0.0.0:5555", db_text)
            self.assertNotIn("CLIENT_ERROR", db_text)

            # Filter strictly by Network/Port errors
            app.var_event_filter.set(EVENT_FILTER_KEY_TO_LABEL["ERR_NETWORK"])
            app._rerender_log()
            net_text = app.log_text.get("1.0", "end")
            self.assertIn("Port 0.0.0.0:5555", net_text)
            self.assertNotIn("Database write failed", net_text)

            # Filter strictly by Critical errors
            app.var_event_filter.set(EVENT_FILTER_KEY_TO_LABEL["CRITICAL"])
            app._rerender_log()
            crit_text = app.log_text.get("1.0", "end")
            self.assertIn("Server exited unexpectedly", crit_text)
            self.assertNotIn("Port 0.0.0.0:5555", crit_text)

            # Toggle badge switches to ALL_ERRORS then back to ALL
            app._toggle_all_errors_filter()
            self.assertEqual(app._current_event_filter_key(), "ALL_ERRORS")
            app._toggle_all_errors_filter()
            self.assertEqual(app._current_event_filter_key(), "ALL")
            all_text = app.log_text.get("1.0", "end")
            self.assertIn("STATUS connections=0", all_text)

            # Checkbox "Ẩn log STATUS (5s)" still hides STATUS lines
            app.var_hide_status.set(True)
            app._rerender_log()
            self.assertNotIn("STATUS connections=0", app.log_text.get("1.0", "end"))
        finally:
            app.closing = True
            app._cancel_polls()
            try:
                logging.getLogger().removeHandler(app.log_handler)
            except Exception:
                pass
            root.destroy()


if __name__ == "__main__":
    unittest.main()
