import os
import json
import sqlite3
import threading
import mimetypes
from pathlib import Path
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP_DIR = Path(__file__).resolve().parent
INCOMING_DIR = APP_DIR / "Incoming"
DB_PATH = APP_DIR / "clipperdogg.db"
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
PLATFORMS = ("YouTube", "Instagram", "Facebook")
KEYRING_SERVICE = "ClipperDoggAutoPublisher"
KEYRING_USERNAME = "GeminiAPIKey"
YOUTUBE_TOKEN_USERNAME = "YouTubeOAuthToken"
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
YOUTUBE_CLIENT_SECRETS = APP_DIR / "client_secrets.json"
DEFAULT_MODEL = "gemini-3.8-flash"


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS clips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_path TEXT NOT NULL UNIQUE,
            file_name TEXT NOT NULL,
            file_size INTEGER NOT NULL DEFAULT 0,
            added_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Draft',
            context TEXT NOT NULL DEFAULT '',
            analysis TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS captions (
            clip_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (clip_id, platform),
            FOREIGN KEY (clip_id) REFERENCES clips(id) ON DELETE CASCADE
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        )
    """)
    conn.execute("INSERT OR IGNORE INTO settings(setting_key, setting_value) VALUES('daily_target', '5')")
    conn.execute(
        "INSERT OR IGNORE INTO settings(setting_key, setting_value) VALUES('gemini_model', ?)",
        (DEFAULT_MODEL,)
    )
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(clips)").fetchall()}
    if "context" not in columns:
        conn.execute("ALTER TABLE clips ADD COLUMN context TEXT NOT NULL DEFAULT ''")
    if "analysis" not in columns:
        conn.execute("ALTER TABLE clips ADD COLUMN analysis TEXT NOT NULL DEFAULT ''")
    conn.commit()
    return conn


def extract_json(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]
        if text.endswith("```"):
            text = text[:-3]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        first, last = text.find("{"), text.rfind("}")
        if first >= 0 and last > first:
            return json.loads(text[first:last + 1])
        raise ValueError("The AI returned an unexpected response format. Please try again.")


def analyze_video_with_gemini(video_path, api_key, model, extra_context=""):
    """Upload one clip to Gemini, analyse its visuals/audio, then delete the remote file."""
    try:
        from google import genai
    except ImportError as exc:
        raise RuntimeError("Gemini package is missing. Run install.bat and try again.") from exc

    client = genai.Client(api_key=api_key)
    uploaded = None
    mime_type, _ = mimetypes.guess_type(str(video_path))
    if not mime_type or not mime_type.startswith("video/"):
        mime_type = "video/mp4"

    prompt = f"""
You are the short-form video editor and social media strategist for ClipperDogg.
Watch and analyse the ACTUAL attached video, including visible action, scene changes,
on-screen text where legible, and audible speech/sound where available. Do not invent
events, dialogue, character names, movie/game titles, or facts that are not clear.
If the source appears to be copyrighted entertainment, describe the clip accurately
without claiming ownership or inventing attribution.

Optional user context (treat as a hint, verify against the video):
{extra_context if extra_context else "No additional context supplied."}

Create content for a short-form clip. Write distinct platform-specific copy:
- YouTube: concise clickable Shorts title, description and relevant hashtags.
- Instagram: natural Reel caption with a strong first-line hook and relevant hashtags.
- Facebook: engaging Reels caption/description and relevant hashtags.
Use a mix of highly relevant niche tags and a few broader discovery tags. Do not call
hashtags "trending" or claim they are viral/live-trending unless verified with live data.
Avoid hashtag stuffing, misleading clickbait, unsupported claims, and repetitive copy.
Return ONLY valid JSON with exactly this structure:
{{
  "analysis": "2-5 sentence factual summary of what happens in the video; mention speech only if understood",
  "youtube_title": "title",
  "youtube_caption": "description/caption including hashtags",
  "instagram_caption": "caption including hashtags",
  "facebook_caption": "caption including hashtags",
  "content_category": "best-fit category",
  "hook_options": ["hook 1", "hook 2", "hook 3"],
  "hashtags": ["#tag1", "#tag2", "#tag3"]
}}
"""
    try:
        uploaded = client.files.upload(
            file=str(video_path),
            config={"mime_type": mime_type}
        )

        # Wait until Gemini has finished processing the uploaded video.
        state = getattr(uploaded, "state", None)
        state_name = str(getattr(state, "name", state)).upper() if state is not None else ""
        attempts = 0
        while state_name and "PROCESSING" in state_name and attempts < 90:
            import time
            time.sleep(2)
            uploaded = client.files.get(name=uploaded.name)
            state = getattr(uploaded, "state", None)
            state_name = str(getattr(state, "name", state)).upper() if state is not None else ""
            attempts += 1
        if "FAILED" in state_name:
            raise RuntimeError("Gemini could not process this video file.")

        response = client.models.generate_content(
            model=model,
            contents=[uploaded, prompt]
        )
        result = extract_json(getattr(response, "text", ""))
        required = ("analysis", "youtube_title", "youtube_caption",
                    "instagram_caption", "facebook_caption")
        missing = [key for key in required if not isinstance(result.get(key), str) or not result[key].strip()]
        if missing:
            raise RuntimeError("Gemini's response was incomplete. Missing: " + ", ".join(missing))
        return result
    finally:
        if uploaded is not None:
            try:
                client.files.delete(name=uploaded.name)
            except Exception:
                pass


def youtube_credentials_from_store():
    """Load and refresh the YouTube OAuth token stored in Windows Credential Manager."""
    try:
        import keyring
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
    except ImportError as exc:
        raise RuntimeError("YouTube dependencies are missing. Run install.bat first.") from exc
    token_json = keyring.get_password(KEYRING_SERVICE, YOUTUBE_TOKEN_USERNAME)
    if not token_json:
        return None
    try:
        creds = Credentials.from_authorized_user_info(json.loads(token_json), YOUTUBE_SCOPES)
    except Exception as exc:
        raise RuntimeError("Saved YouTube authorization could not be read. Disconnect and reconnect YouTube.") from exc
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        keyring.set_password(KEYRING_SERVICE, YOUTUBE_TOKEN_USERNAME, creds.to_json())
    return creds if creds.valid else None

def connect_youtube_account():
    """Run Google's installed-app OAuth flow and store the resulting token securely."""
    existing = youtube_credentials_from_store()
    if existing:
        return existing
    if not YOUTUBE_CLIENT_SECRETS.exists():
        raise RuntimeError("client_secrets.json was not found beside main.py. Place your downloaded Desktop OAuth JSON file there.")
    try:
        import keyring
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:
        raise RuntimeError("YouTube dependencies are missing. Run install.bat first.") from exc
    flow = InstalledAppFlow.from_client_secrets_file(str(YOUTUBE_CLIENT_SECRETS), scopes=YOUTUBE_SCOPES)
    creds = flow.run_local_server(host="localhost", port=0, open_browser=True)
    keyring.set_password(KEYRING_SERVICE, YOUTUBE_TOKEN_USERNAME, creds.to_json())
    if not keyring.get_password(KEYRING_SERVICE, YOUTUBE_TOKEN_USERNAME):
        raise RuntimeError("Google authorization succeeded, but Windows Credential Manager did not save the token.")
    return creds

def upload_video_to_youtube(video_path, title, description, privacy_status="private", progress_callback=None):
    """Upload one video using YouTube's resumable videos.insert API."""
    try:
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload
    except ImportError as exc:
        raise RuntimeError("YouTube upload packages are missing. Run install.bat first.") from exc
    creds = youtube_credentials_from_store()
    if not creds:
        raise RuntimeError("YouTube is not connected. Click Connect YouTube first.")
    path = Path(video_path)
    if not path.is_file():
        raise RuntimeError(f"Video file not found: {path}")
    if privacy_status not in ("private", "unlisted", "public"):
        raise RuntimeError("Invalid YouTube privacy setting.")
    title = (title or path.stem).strip().replace("\n", " ")[:100]
    description = (description or "").strip()
    tags = list(dict.fromkeys(tag.lstrip("#") for tag in re.findall(r"#[\w]+", description)))[:15]
    youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
    body = {"snippet": {"title": title, "description": description[:5000], "categoryId": "22", "tags": tags},
            "status": {"privacyStatus": privacy_status, "selfDeclaredMadeForKids": False}}
    media = MediaFileUpload(str(path), mimetype=mimetypes.guess_type(str(path))[0] or "video/*",
                            chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status and progress_callback:
            progress_callback(int(status.progress() * 100))
    return response


class ClipperDoggApp:
    def __init__(self, root):
        self.root = root
        self.root.title("ClipperDogg Auto Publisher — Version 4 (YouTube)")
        self.root.geometry("1160x820")
        self.root.minsize(940, 680)
        self.conn = connect_db()
        self.selected_clip_id = None
        self.caption_widgets = {}
        self.analysis_widget = None
        self.is_generating = False
        self.api_key = self.load_api_key()
        self._build_ui()
        self.refresh_queue()
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def load_api_key(self):
        try:
            import keyring
            return keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME) or ""
        except Exception:
            return ""

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        header = ttk.Frame(self.root, padding=(16, 12))
        header.pack(fill="x")
        top = ttk.Frame(header)
        top.pack(fill="x")
        ttk.Label(top, text="ClipperDogg Auto Publisher",
                  font=("Segoe UI", 19, "bold")).pack(side="left")
        ttk.Button(top, text="Gemini API Settings", command=self.api_settings).pack(side="right")
        ttk.Button(top, text="Connect YouTube", command=self.connect_youtube).pack(side="right", padx=8)
        ttk.Label(header, text="AI video + audio analysis • Platform-specific captions • Local video queue",
                  font=("Segoe UI", 9)).pack(anchor="w", pady=(3, 0))

        toolbar = ttk.Frame(self.root, padding=(16, 0, 16, 9))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="＋ Import Videos", command=self.import_videos).pack(side="left")
        ttk.Button(toolbar, text="Scan Incoming Folder", command=self.scan_incoming).pack(side="left", padx=8)
        self.ai_button = ttk.Button(toolbar, text="✨ Analyse Video & Generate AI Captions",
                                    command=self.generate_ai_selected)
        self.ai_button.pack(side="left")
        ttk.Button(toolbar, text="Refresh", command=self.refresh_queue).pack(side="left", padx=8)
        ttk.Button(toolbar, text="Upload to YouTube", command=self.upload_youtube_selected).pack(side="left", padx=4)

        settings = ttk.LabelFrame(self.root, text="Publishing target (scheduler setting for future versions)", padding=9)
        settings.pack(fill="x", padx=16, pady=(0, 9))
        ttk.Label(settings, text="Daily target per platform:").pack(side="left")
        self.target_var = tk.StringVar(value=self.get_setting("daily_target", "5"))
        ttk.Spinbox(settings, from_=1, to=100, width=6, textvariable=self.target_var).pack(side="left", padx=8)
        ttk.Button(settings, text="Save Target", command=self.save_target).pack(side="left")
        ttk.Label(settings, text="Default: 5 clips × 3 platforms = 15 platform posts/day",
                  foreground="#555").pack(side="left", padx=14)
        ttk.Label(settings, text="YouTube visibility:").pack(side="left", padx=(18, 4))
        self.youtube_privacy_var = tk.StringVar(value=self.get_setting("youtube_privacy", "private"))
        privacy_box = ttk.Combobox(settings, textvariable=self.youtube_privacy_var,
                                   values=("private", "unlisted", "public"), state="readonly", width=10)
        privacy_box.pack(side="left")
        privacy_box.bind("<<ComboboxSelected>>",
                         lambda _e: self.set_setting("youtube_privacy", self.youtube_privacy_var.get()))

        body = ttk.Panedwindow(self.root, orient="vertical")
        body.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        queue_frame = ttk.LabelFrame(body, text="Video queue", padding=7)
        body.add(queue_frame, weight=3)
        columns = ("id", "file", "status", "added", "size")
        self.tree = ttk.Treeview(queue_frame, columns=columns, show="headings", selectmode="browse")
        for col, title, width, anchor in [
            ("id", "ID", 50, "center"), ("file", "Video", 440, "w"),
            ("status", "Status", 180, "center"), ("added", "Added", 155, "center"),
            ("size", "Size", 90, "e")
        ]:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor=anchor)
        yscroll = ttk.Scrollbar(queue_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)

        content_frame = ttk.LabelFrame(body, text="AI video analysis and platform captions", padding=7)
        body.add(content_frame, weight=5)
        context_row = ttk.Frame(content_frame)
        context_row.pack(fill="x", pady=(0, 6))
        ttk.Label(context_row, text="Optional context or instructions for AI:").pack(anchor="w")
        self.context_text = tk.Text(context_row, height=2, wrap="word", font=("Segoe UI", 9))
        self.context_text.pack(fill="x", pady=(3, 2))
        ttk.Label(context_row, text="Gemini analyses the actual video and audio. Context is optional; it can help identify a known game, film, character or desired tone.",
                  foreground="#555", wraplength=1000).pack(anchor="w")

        self.notebook = ttk.Notebook(content_frame)
        self.notebook.pack(fill="both", expand=True, pady=(6, 0))
        analysis_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(analysis_tab, text="AI Video Analysis")
        self.analysis_widget = tk.Text(analysis_tab, height=7, wrap="word", font=("Segoe UI", 10), undo=True)
        self.analysis_widget.pack(fill="both", expand=True)
        for platform in PLATFORMS:
            tab = ttk.Frame(self.notebook, padding=8)
            self.notebook.add(tab, text=platform)
            text_box = tk.Text(tab, height=7, wrap="word", font=("Segoe UI", 10), undo=True)
            text_box.pack(fill="both", expand=True)
            self.caption_widgets[platform] = text_box
            button_row = ttk.Frame(tab)
            button_row.pack(fill="x", pady=(7, 0))
            ttk.Button(button_row, text="Save caption", command=lambda p=platform: self.save_caption(p)).pack(side="left")
            ttk.Button(button_row, text="Copy caption", command=lambda p=platform: self.copy_caption(p)).pack(side="left", padx=8)

        footer = ttk.Frame(self.root, padding=(16, 0, 16, 10))
        footer.pack(fill="x")
        self.status_var = tk.StringVar(value="Ready. Connect YouTube to enable video uploads; Gemini remains available separately.")
        ttk.Label(footer, textvariable=self.status_var, foreground="#444").pack(side="left", fill="x", expand=True)
        ttk.Button(footer, text="Remove Selected", command=self.remove_selected).pack(side="right")

    def get_setting(self, key, default):
        row = self.conn.execute("SELECT setting_value FROM settings WHERE setting_key=?", (key,)).fetchone()
        return row["setting_value"] if row else default

    def set_setting(self, key, value):
        self.conn.execute(
            "INSERT INTO settings(setting_key, setting_value) VALUES(?, ?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (key, str(value))
        )
        self.conn.commit()

    def api_settings(self):
        win = tk.Toplevel(self.root)
        win.title("Gemini API Settings")
        win.geometry("600x360")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()
        frame = ttk.Frame(win, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Google Gemini API configuration",
                  font=("Segoe UI", 14, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Create a key in Google AI Studio, then enter it below. The key is stored in Windows Credential Manager via Python keyring; it is not written into the project database or source files.",
                  wraplength=550).pack(anchor="w", pady=(8, 12))
        ttk.Label(frame, text="Gemini API key:").pack(anchor="w")
        key_var = tk.StringVar(value=self.api_key)
        key_entry = ttk.Entry(frame, textvariable=key_var, show="•", width=70)
        key_entry.pack(fill="x", pady=(3, 8))
        ttk.Label(frame, text="Model name:").pack(anchor="w")
        model_var = tk.StringVar(value=self.get_setting("gemini_model", DEFAULT_MODEL))
        ttk.Entry(frame, textvariable=model_var, width=45).pack(anchor="w", pady=(3, 8))
        ttk.Label(frame, text="Free-tier warning: free-tier availability, supported models, RPM/RPD limits and quotas can change. On Google's free tier, submitted content may be used to improve Google products. Avoid uploading private or sensitive videos. Paid-tier terms differ.",
                  foreground="#8a4b00", wraplength=550).pack(anchor="w", pady=(2, 12))

        def save_key():
            key = key_var.get().strip()
            model = model_var.get().strip() or DEFAULT_MODEL
            if not key:
                messagebox.showerror("API key required", "Enter your Gemini API key.", parent=win)
                return
            try:
                import keyring
                keyring.set_password(KEYRING_SERVICE, KEYRING_USERNAME, key)
                saved = keyring.get_password(KEYRING_SERVICE, KEYRING_USERNAME)
                if saved != key:
                    raise RuntimeError("Credential could not be read back from the secure store.")
            except Exception as exc:
                messagebox.showerror(
                    "Secure storage unavailable",
                    "Could not securely save the key in Windows Credential Manager.\n"
                    "Install dependencies with install.bat and try again.\n\nDetails: " + str(exc),
                    parent=win
                )
                return
            self.api_key = key
            self.set_setting("gemini_model", model)
            self.status_var.set("Gemini API key saved securely. Select a clip and run AI analysis.")
            win.destroy()

        def remove_key():
            try:
                import keyring
                keyring.delete_password(KEYRING_SERVICE, KEYRING_USERNAME)
            except Exception:
                pass
            self.api_key = ""
            key_var.set("")
            self.status_var.set("Gemini API key removed from secure storage.")
            win.destroy()

        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Save Securely", command=save_key).pack(side="left")
        ttk.Button(buttons, text="Remove Saved Key", command=remove_key).pack(side="left", padx=8)
        ttk.Button(buttons, text="Close", command=win.destroy).pack(side="right")
        key_entry.focus_set()


    def connect_youtube(self):
        self.status_var.set("Opening Google sign-in to connect your YouTube channel...")
        def worker():
            try:
                creds = connect_youtube_account()
                self.root.after(0, lambda: self.on_youtube_connected(creds))
            except Exception as exc:
                msg = str(exc)
                self.root.after(0, lambda m=msg: self.on_youtube_error("YouTube connection failed", m))
        threading.Thread(target=worker, daemon=True).start()

    def on_youtube_connected(self, _creds):
        if not self.root.winfo_exists(): return
        self.status_var.set("YouTube authorization saved securely. You can now upload a video.")
        messagebox.showinfo("YouTube connected", "Google authorization completed. The upload permission is saved in Windows Credential Manager.")

    def on_youtube_error(self, title, error):
        if not self.root.winfo_exists(): return
        self.status_var.set(title + ".")
        messagebox.showerror(title, error)

    def upload_youtube_selected(self):
        if not self.selected_clip_id:
            messagebox.showinfo("Select a clip", "Select a video in the queue first.")
            return
        row = self.conn.execute("SELECT file_path, file_name FROM clips WHERE id=?", (self.selected_clip_id,)).fetchone()
        if not row: return
        video_path = Path(row["file_path"])
        if not video_path.exists():
            messagebox.showerror("Video not found", f"The original video could not be found:\n{video_path}")
            return
        caption_text = self.caption_widgets["YouTube"].get("1.0", "end-1c").strip()
        if not caption_text:
            messagebox.showinfo("YouTube caption required", "Generate or enter a YouTube title and description before uploading.")
            return
        if "\n\n" in caption_text:
            title, description = caption_text.split("\n\n", 1)
        elif "\n" in caption_text:
            title, description = caption_text.split("\n", 1)
        else:
            title, description = caption_text, ""
        privacy = self.youtube_privacy_var.get()
        if not messagebox.askyesno("Confirm YouTube upload",
            f"Upload this video to the connected YouTube channel?\n\nTitle: {title[:100]}\nVisibility: {privacy}\n\nThe default is Private. Confirm only if this is the correct video and channel."):
            return
        clip_id = self.selected_clip_id
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute("INSERT INTO captions(clip_id, platform, caption, updated_at) VALUES(?, 'YouTube', ?, ?) ON CONFLICT(clip_id, platform) DO UPDATE SET caption=excluded.caption, updated_at=excluded.updated_at", (clip_id, caption_text, now))
        self.conn.execute("UPDATE clips SET status='YouTube upload running' WHERE id=?", (clip_id,))
        self.conn.commit(); self.refresh_queue()
        self.status_var.set("Uploading to YouTube using resumable upload. Keep ClipperDogg open...")
        def progress(pct):
            self.root.after(0, lambda value=pct: self.status_var.set(f"Uploading to YouTube: {value}%"))
        def worker():
            try:
                result = upload_video_to_youtube(video_path, title, description, privacy, progress)
                video_id = result.get("id", "")
                self.root.after(0, lambda: self.on_youtube_upload_success(clip_id, video_id))
            except Exception as exc:
                msg = str(exc)
                self.root.after(0, lambda m=msg: self.on_youtube_upload_failed(clip_id, m))
        threading.Thread(target=worker, daemon=True).start()

    def on_youtube_upload_success(self, clip_id, video_id):
        if not self.root.winfo_exists(): return
        self.conn.execute("UPDATE clips SET status='YouTube uploaded' WHERE id=?", (clip_id,)); self.conn.commit(); self.refresh_queue()
        url = f"https://www.youtube.com/watch?v={video_id}" if video_id else ""
        self.status_var.set("YouTube upload completed.")
        messagebox.showinfo("YouTube upload complete", f"Your video was uploaded successfully.\n\n{url}\n\nYouTube may need additional time to process it.")

    def on_youtube_upload_failed(self, clip_id, error):
        if not self.root.winfo_exists(): return
        self.conn.execute("UPDATE clips SET status='YouTube upload failed' WHERE id=?", (clip_id,)); self.conn.commit(); self.refresh_queue()
        self.status_var.set("YouTube upload failed. See details.")
        messagebox.showerror("YouTube upload failed", error)

    def save_target(self):
        try:
            value = int(self.target_var.get())
            if not 1 <= value <= 100:
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid target", "Enter a whole number from 1 to 100.")
            return
        self.set_setting("daily_target", value)
        self.status_var.set(f"Daily target saved: {value} clips per platform.")

    def add_file(self, file_path):
        path = Path(file_path).expanduser().resolve()
        if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
            return False
        try:
            self.conn.execute(
                "INSERT OR IGNORE INTO clips(file_path, file_name, file_size, added_at, status) "
                "VALUES(?, ?, ?, ?, 'Draft')",
                (str(path), path.name, path.stat().st_size, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
            )
            self.conn.commit()
            return self.conn.execute("SELECT changes()").fetchone()[0] > 0
        except (OSError, sqlite3.Error):
            return False

    def import_videos(self):
        paths = filedialog.askopenfilenames(
            title="Select video clips",
            filetypes=[("Supported videos", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v"), ("All files", "*.*")]
        )
        if paths:
            added = sum(1 for path in paths if self.add_file(path))
            self.refresh_queue()
            self.status_var.set(f"Imported {added} new video(s).")

    def scan_incoming(self):
        INCOMING_DIR.mkdir(exist_ok=True)
        added = sum(1 for path in INCOMING_DIR.iterdir()
                    if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS and self.add_file(path))
        self.refresh_queue()
        self.status_var.set(f"Incoming folder scan complete: {added} new video(s) added.")

    def refresh_queue(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        rows = self.conn.execute("SELECT * FROM clips ORDER BY id DESC").fetchall()
        for row in rows:
            self.tree.insert("", "end", iid=str(row["id"]),
                             values=(row["id"], row["file_name"], row["status"], row["added_at"],
                                     f"{row['file_size'] / (1024 * 1024):.1f} MB"))
        if self.selected_clip_id and self.tree.exists(str(self.selected_clip_id)):
            self.tree.selection_set(str(self.selected_clip_id))

    def on_select(self, _event=None):
        selection = self.tree.selection()
        if selection:
            self.selected_clip_id = int(selection[0])
            self.load_clip_content()

    def load_clip_content(self):
        if not self.selected_clip_id:
            return
        clip = self.conn.execute("SELECT context, analysis FROM clips WHERE id=?",
                                  (self.selected_clip_id,)).fetchone()
        self.context_text.delete("1.0", "end")
        self.analysis_widget.delete("1.0", "end")
        if clip:
            self.context_text.insert("1.0", clip["context"] or "")
            self.analysis_widget.insert("1.0", clip["analysis"] or "")
        for platform in PLATFORMS:
            row = self.conn.execute("SELECT caption FROM captions WHERE clip_id=? AND platform=?",
                                    (self.selected_clip_id, platform)).fetchone()
            box = self.caption_widgets[platform]
            box.delete("1.0", "end")
            if row:
                box.insert("1.0", row["caption"])

    def generate_ai_selected(self):
        if self.is_generating:
            return
        if not self.selected_clip_id:
            messagebox.showinfo("Select a clip", "Select a video in the queue first.")
            return
        if not self.api_key:
            messagebox.showinfo("Gemini API key needed",
                                "Open Gemini API Settings and save your Google AI Studio API key first.")
            self.api_settings()
            return
        row = self.conn.execute("SELECT file_path, file_name FROM clips WHERE id=?",
                                (self.selected_clip_id,)).fetchone()
        if not row:
            return
        video_path = Path(row["file_path"])
        if not video_path.exists():
            messagebox.showerror("Video not found", f"The original video could not be found:\n{video_path}")
            return
        context = self.context_text.get("1.0", "end-1c").strip()
        self.conn.execute("UPDATE clips SET context=?, status='AI analysis running' WHERE id=?",
                          (context, self.selected_clip_id))
        self.conn.commit()
        clip_id = self.selected_clip_id
        model = self.get_setting("gemini_model", DEFAULT_MODEL)
        api_key = self.api_key
        self.is_generating = True
        self.ai_button.configure(state="disabled")
        self.status_var.set("Uploading video to Gemini and analysing video/audio. This may take a few minutes.")
        self.refresh_queue()

        def worker():
            try:
                result = analyze_video_with_gemini(video_path, api_key, model, context)
                self.root.after(0, lambda: self.on_ai_success(clip_id, result))
            except Exception as exc:
                error_text = str(exc)
                self.root.after(0, lambda e=error_text: self.on_ai_error(clip_id, e))

        threading.Thread(target=worker, daemon=True).start()

    def on_ai_success(self, clip_id, result):
        if not self.root.winfo_exists():
            return
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute("UPDATE clips SET analysis=?, status='AI captions ready' WHERE id=?",
                          (result["analysis"], clip_id))
        platform_values = {
            "YouTube": result["youtube_title"].strip() + "\n\n" + result["youtube_caption"].strip(),
            "Instagram": result["instagram_caption"].strip(),
            "Facebook": result["facebook_caption"].strip()
        }
        for platform, caption in platform_values.items():
            self.conn.execute(
                "INSERT INTO captions(clip_id, platform, caption, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(clip_id, platform) DO UPDATE SET caption=excluded.caption, updated_at=excluded.updated_at",
                (clip_id, platform, caption, now)
            )
        self.conn.commit()
        self.selected_clip_id = clip_id
        self.load_clip_content()
        self.refresh_queue()
        self.is_generating = False
        self.ai_button.configure(state="normal")
        self.status_var.set("Gemini video/audio analysis complete. Review the analysis and platform captions.")

    def on_ai_error(self, clip_id, error):
        if not self.root.winfo_exists():
            return
        self.conn.execute("UPDATE clips SET status='AI analysis failed' WHERE id=?", (clip_id,))
        self.conn.commit()
        self.refresh_queue()
        self.is_generating = False
        self.ai_button.configure(state="normal")
        self.status_var.set("AI analysis failed. See the error message.")
        messagebox.showerror(
            "Gemini analysis failed",
            "The video was not captioned. Check your internet connection, API key, model access, "
            "quota and video format.\n\n" + error
        )

    def save_caption(self, platform):
        if not self.selected_clip_id:
            messagebox.showinfo("Select a clip", "Select a video in the queue first.")
            return
        caption = self.caption_widgets[platform].get("1.0", "end-1c").strip()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            "INSERT INTO captions(clip_id, platform, caption, updated_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(clip_id, platform) DO UPDATE SET caption=excluded.caption, updated_at=excluded.updated_at",
            (self.selected_clip_id, platform, caption, now)
        )
        self.conn.commit()
        self.status_var.set(f"{platform} caption saved.")

    def copy_caption(self, platform):
        caption = self.caption_widgets[platform].get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(caption)
        self.status_var.set(f"{platform} caption copied to clipboard.")

    def remove_selected(self):
        if not self.selected_clip_id:
            messagebox.showinfo("Select a clip", "Select a video in the queue first.")
            return
        if not messagebox.askyesno("Remove clip", "Remove this clip from the local queue? The original video file will not be deleted."):
            return
        self.conn.execute("DELETE FROM captions WHERE clip_id=?", (self.selected_clip_id,))
        self.conn.execute("DELETE FROM clips WHERE id=?", (self.selected_clip_id,))
        self.conn.commit()
        self.selected_clip_id = None
        self.load_clip_content()
        self.refresh_queue()
        self.status_var.set("Clip removed from queue. Original video file was kept.")

    def on_close(self):
        self.conn.close()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = ClipperDoggApp(root)
    root.mainloop()
