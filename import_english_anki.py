"""
Bulk Add Words (Oxford) - Anki add-on

Tools -> "Thêm từ mới hàng loạt (Oxford)": dán nhiều từ (mỗi từ một dòng), chọn note type
và deck. Với mỗi từ, add-on mở trang www.oxfordlearnersdictionaries.com và tạo note với:
  Word      = từ đã nhập
  Phonetic  = phiên âm Anh + Mỹ lấy từ Oxford, dạng "/uk/ /us/"
  Sound     = audio giọng MỸ tải từ Oxford về media (1 thẻ <audio>)
              (không có audio Mỹ: dùng `say` của Mac nếu có)
  Image     = ảnh minh hoạ của Oxford nếu trang có, không thì <img src="default.png" ...>
  WordType, Example, Content = rỗng (WordType có thể bật bằng FILL_WORDTYPE)

Từ đã có (cùng note type, cùng Word) bị bỏ qua. Từ không tìm thấy trên Oxford được báo lại.
Chạy được trên macOS và Windows.
"""

import html
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from urllib.parse import urlparse

import requests
from anki.collection import OpChanges
from aqt import mw
from aqt.operations import CollectionOp
from aqt.qt import (
    QAction,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)
from aqt.utils import showInfo, showText

# ====== CẤU HÌNH ======
NOTETYPE_HINT = "AnkiFlashTemplate"  # note type có tên chứa chuỗi này sẽ được chọn sẵn
WORD_FIELD = "Word"
SOUND_FIELD = "Sound"
IMAGE_FIELD = "Image"
PHONETIC_FIELD = "Phonetic"
WORDTYPE_FIELD = "WordType"
COPYRIGHT_FIELD = "Copyright"

FILL_WORDTYPE = False  # True: điền loại từ tiếng Anh của Oxford (noun, verb...) vào WordType
COPYRIGHT_TEXT = (
    "© This card's content is collected from the following dictionaries: "
    "Oxford Advanced Learner's Dictionary"
)  # để "" nếu không muốn điền trường Copyright

DEFAULT_IMAGE = '<img src="default.png" width="356">'  # file default.png phải có trong media
IMAGE_WIDTH = 356
TAG = "bulk_add"  # tag gắn vào note mới: tag:bulk_add
FALLBACK_SAY = True  # không có audio Mỹ trên Oxford thì tạo bằng `say` (chỉ Mac)
VOICE = "Samantha"

# Nếu bị Cloudflare chặn: dán cookie cf_clearance từ trình duyệt vào COOKIE và
# đặt USER_AGENT đúng bằng user-agent của trình duyệt đó (xem hướng dẫn).
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
COOKIE = ""  # ví dụ: "cf_clearance=xxxxxxxx"
DELAY = (0.7, 1.4)  # nghỉ ngẫu nhiên sau mỗi request (giây)
# ======================

BASE = "https://www.oxfordlearnersdictionaries.com"
MP3_RE = re.compile(r'data-src-mp3="([^"]+)"')
IMG_RE = re.compile(
    r"""(?:https?://www\.oxfordlearnersdictionaries\.com)?/media/(?:american_)?english/"""
    r"""(?:fullsize|thumb)/[^"'\s)>]+?\.(?:jpg|jpeg|png|gif)""",
    re.I,
)
POS_RE = re.compile(r'<span class="pos">(.*?)</span>', re.S)
SPAN_TOKEN_RE = re.compile(r"</?span\b[^>]*>", re.I)


class Blocked(Exception):
    pass


# ---------- tiện ích ----------
def _parse_words(text):
    words, seen = [], set()
    for line in text.splitlines():
        w = re.sub(r"^\s*(?:[-*\u2022]|\d+[.)])\s+", "", line).strip()  # bỏ gạch đầu dòng/số
        if w and w.lower() not in seen:
            seen.add(w.lower())
            words.append(w)
    return words


def _esc(s):
    """Escape cho chuỗi tìm kiếm của Anki đặt trong dấu nháy kép."""
    return re.sub(r'([\\"*_])', r"\\\1", s)


def _entry_slug(word):
    s = unicodedata.normalize("NFKD", word).encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"\s+", "-", s.strip().lower())
    return re.sub(r"[^a-z0-9\-]+", "", s)


def _plain(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def _err(e):
    if isinstance(e, subprocess.CalledProcessError) and e.stderr:
        return e.stderr.decode("utf-8", "ignore").strip()
    return str(e)


# ---------- mạng ----------
def _headers():
    h = {"User-Agent": USER_AGENT, "Referer": BASE + "/", "Accept": "*/*"}
    if COOKIE:
        h["Cookie"] = COOKIE
    return h


def _get(url):
    r = requests.get(url, headers=_headers(), timeout=30)
    if r.headers.get("cf-mitigated") == "challenge" or r.status_code in (403, 429, 503):
        raise Blocked()
    return r


def _fetch_entry(word):
    """Trả về HTML trang từ điển, hoặc None nếu không có trang."""
    slug = _entry_slug(word)
    if not slug:
        return None
    for path in (slug, slug + "_1"):
        r = _get(f"{BASE}/definition/english/{path}")
        time.sleep(random.uniform(*DELAY))
        if r.status_code == 404:
            continue
        r.raise_for_status()
        if "Just a moment" in r.text[:3000]:
            raise Blocked()
        return r.text
    return None


def _download(url):
    if url.startswith("/"):
        url = BASE + url
    r = _get(url)
    time.sleep(random.uniform(*DELAY))
    r.raise_for_status()
    if "text/html" in r.headers.get("Content-Type", ""):
        raise Blocked()
    if len(r.content) < 500:
        raise RuntimeError("file tải về quá nhỏ, có thể không phải audio/ảnh")
    return r.content


# ---------- phân tích trang ----------
def _phon_after(page, marker):
    i = page.find(marker)
    if i < 0:
        return None
    j = page.find('<span class="phon">', i)
    if j < 0 or j - i > 2000:
        return None
    depth = 0
    for m in SPAN_TOKEN_RE.finditer(page, j):
        depth += -1 if m.group(0).startswith("</") else 1
        if depth == 0:
            inner = _plain(page[j:m.end()]).strip("/ ")
            return f"/{inner}/" if inner else None
    return None


def _parse(page):
    mp3s = MP3_RE.findall(page)
    us = [u for u in mp3s if re.search(r"us_pron|__us_", u)]
    br = _phon_after(page, 'class="phons_br"')
    am = _phon_after(page, 'class="phons_n_am"')
    phon = " ".join(p for p in (br, am) if p)

    imgs = IMG_RE.findall(page)
    imgs = [u for u in imgs if "/fullsize/" in u] + [u for u in imgs if "/thumb/" in u]
    pos = POS_RE.search(page)
    return {
        "mp3_us": us[0] if us else None,
        "mp3_any": mp3s[0] if mp3s else None,
        "phon": phon,
        "pos": _plain(pos.group(1)) if pos else "",
        "img": imgs[0] if imgs else None,
    }


# ---------- audio / ảnh ----------
def _audio_tag(fname, mime):
    return (
        f'<audio src="{fname}" type="{mime}" preload="auto" autobuffer="" '
        f'controls="">[sound:{fname}]</audio>'
    )


def _make_say(col, word, tmp):
    slug = re.sub(r"[^a-z0-9]+", "_", _entry_slug(word).lower()).strip("_") or "w"
    fname = f"say_{slug}.wav"
    if not col.media.have(fname):
        path = os.path.join(tmp, fname)
        subprocess.run(
            [
                "say", "-v", VOICE, "-o", path,
                "--file-format=WAVE", "--data-format=LEI16@22050", "-f", "-",
            ],
            input=word.encode("utf-8"),
            check=True,
            capture_output=True,
            timeout=30,
        )
        with open(path, "rb") as f:
            data = f.read()
        if not data:
            raise RuntimeError("file rỗng")
        fname = col.media.write_data(fname, data)
    return _audio_tag(fname, "audio/wav")


def _save_remote(col, url):
    fname = "oxford_" + os.path.basename(urlparse(url).path)
    if not col.media.have(fname):
        fname = col.media.write_data(fname, _download(url))
    return fname


# ---------- giao diện ----------
def _ask():
    col = mw.col
    dlg = QDialog(mw)
    dlg.setWindowTitle("Thêm từ mới hàng loạt (Oxford)")
    dlg.resize(480, 500)
    lay = QVBoxLayout(dlg)

    lay.addWidget(QLabel("Note type:"))
    nt_box = QComboBox()
    nt_names = sorted(col.models.all_names())
    nt_box.addItems(nt_names)
    for i, n in enumerate(nt_names):
        if NOTETYPE_HINT.lower() in n.lower():
            nt_box.setCurrentIndex(i)
            break
    lay.addWidget(nt_box)

    lay.addWidget(QLabel("Deck:"))
    deck_map = {d.name: d.id for d in col.decks.all_names_and_ids()}
    deck_names = sorted(deck_map)
    deck_box = QComboBox()
    deck_box.addItems(deck_names)
    try:
        cur = col.decks.current()["name"]
        if cur in deck_map:
            deck_box.setCurrentIndex(deck_names.index(cur))
    except Exception:  # noqa: BLE001
        pass
    lay.addWidget(deck_box)

    lay.addWidget(QLabel("Danh sách từ (mỗi từ một dòng):"))
    text = QPlainTextEdit()
    text.setPlaceholderText("beverage\nostrich\nice cream")
    lay.addWidget(text)

    chk_img = QCheckBox("Lấy ảnh từ Oxford (không có thì dùng default.png)")
    chk_img.setChecked(True)
    lay.addWidget(chk_img)

    bb = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    bb.accepted.connect(dlg.accept)
    bb.rejected.connect(dlg.reject)
    lay.addWidget(bb)

    if not dlg.exec():
        return None
    return {
        "nt_name": nt_box.currentText(),
        "deck_id": deck_map.get(deck_box.currentText()),
        "deck_name": deck_box.currentText(),
        "words": _parse_words(text.toPlainText()),
        "image": chk_img.isChecked(),
    }


def run():
    if mw.col is None:
        return
    opts = _ask()
    if opts is None:
        return
    if not opts["words"]:
        showInfo("Chưa nhập từ nào.")
        return

    nt = mw.col.models.by_name(opts["nt_name"])
    keys = [f["name"] for f in nt["flds"]]
    missing = [k for k in (WORD_FIELD, SOUND_FIELD, IMAGE_FIELD) if k not in keys]
    if missing:
        showInfo(f"Note type '{opts['nt_name']}' thiếu trường: {', '.join(missing)}")
        return

    stats = {
        "added": [], "duplicate": [], "not_found": [], "no_audio": [], "say": [],
        "uk_audio": [], "no_image": [], "no_phon": [], "failed": [],
        "pending": [], "blocked": False, "default_png_missing": False,
    }

    def _work(col):
        notetype = col.models.by_name(opts["nt_name"])
        words = opts["words"]
        last = None
        stats["default_png_missing"] = not col.media.have("default.png")

        def setf(note, name, value):
            if name in note.keys():
                note[name] = value

        with tempfile.TemporaryDirectory() as tmp:
            for i, word in enumerate(words):
                mw.taskman.run_on_main(
                    lambda i=i, w=word: mw.progress.update(label=f"{i + 1}/{len(words)}: {w}")
                )
                query = f'"note:{_esc(opts["nt_name"])}" "{WORD_FIELD}:{_esc(word)}"'
                if col.find_notes(query):
                    stats["duplicate"].append(word)
                    continue

                try:
                    page = _fetch_entry(word)
                    if page is None:
                        stats["not_found"].append(word)
                        continue
                    info = _parse(page)
                    if not (info["mp3_us"] or info["mp3_any"] or info["phon"]):
                        stats["not_found"].append(f"{word} (trang có nhưng không đọc được dữ liệu)")
                        continue

                    note = col.new_note(notetype)
                    note[WORD_FIELD] = html.escape(word, quote=False)

                    # --- Phonetic / WordType / Copyright ---
                    if info["phon"]:
                        setf(note, PHONETIC_FIELD, html.escape(info["phon"], quote=False))
                    else:
                        stats["no_phon"].append(word)
                    if FILL_WORDTYPE and info["pos"]:
                        setf(note, WORDTYPE_FIELD, html.escape(info["pos"], quote=False))
                    if COPYRIGHT_TEXT:
                        setf(note, COPYRIGHT_FIELD, html.escape(COPYRIGHT_TEXT, quote=False))

                    # --- Sound ---
                    sound, src = "", info["mp3_us"]
                    if src:
                        try:
                            sound = _audio_tag(_save_remote(col, src), "audio/mpeg")
                        except Blocked:
                            raise
                        except Exception as e:  # noqa: BLE001
                            stats["failed"].append(f"{word} (audio): {_err(e)}")
                    if not sound and FALLBACK_SAY and sys.platform == "darwin":
                        try:
                            sound = _make_say(col, word, tmp)
                            stats["say"].append(word)
                        except Exception as e:  # noqa: BLE001
                            stats["failed"].append(f"{word} (say): {_err(e)}")
                    if not sound and info["mp3_any"]:
                        try:
                            sound = _audio_tag(_save_remote(col, info["mp3_any"]), "audio/mpeg")
                            stats["uk_audio"].append(word)
                        except Blocked:
                            raise
                        except Exception as e:  # noqa: BLE001
                            stats["failed"].append(f"{word} (audio Anh): {_err(e)}")
                    if sound:
                        note[SOUND_FIELD] = sound
                    else:
                        stats["no_audio"].append(word)

                    # --- Image ---
                    img = DEFAULT_IMAGE
                    if opts["image"] and info["img"]:
                        try:
                            fname = _save_remote(col, info["img"])
                            img = f'<img src="{fname}" width="{IMAGE_WIDTH}">'
                        except Blocked:
                            raise
                        except Exception as e:  # noqa: BLE001
                            stats["failed"].append(f"{word} (ảnh): {_err(e)}")
                    if img == DEFAULT_IMAGE:
                        stats["no_image"].append(word)
                    note[IMAGE_FIELD] = img

                    note.tags.append(TAG)
                    last = col.add_note(note, opts["deck_id"])
                    stats["added"].append(word)
                except Blocked:
                    stats["blocked"] = True
                    stats["pending"] = words[i:]
                    break
                except Exception as e:  # noqa: BLE001
                    stats["failed"].append(f"{word}: {_err(e)}")

        return last if last is not None else OpChanges()

    def _report(_changes=None):
        n = len(opts["words"])
        lines = [
            f"Deck: {opts['deck_name']}  |  Note type: {opts['nt_name']}",
            f"Đã thêm: {len(stats['added'])}/{n} từ (tag: {TAG})",
        ]
        if stats["blocked"]:
            lines.append(
                "\nBị Cloudflare chặn nên dừng giữa chừng. Lấy cookie cf_clearance và "
                "User-Agent từ trình duyệt, điền vào COOKIE/USER_AGENT đầu file, khởi động "
                "lại Anki rồi dán lại danh sách (từ đã thêm sẽ tự được bỏ qua).\n"
                f"Chưa xử lý ({len(stats['pending'])}): " + ", ".join(stats["pending"])
            )
        if stats["default_png_missing"]:
            lines.append(
                "\nCẢNH BÁO: media chưa có default.png, thẻ dùng ảnh mặc định sẽ không hiện ảnh. "
                "Copy default.png vào collection.media rồi chạy Tools → Check Media."
            )
        sections = [
            ("duplicate", "Bỏ qua vì đã có"),
            ("not_found", "KHÔNG tìm thấy trên Oxford (kiểm tra chính tả), chưa thêm"),
            ("no_audio", "Không có audio"),
            ("say", "Không có audio Mỹ trên Oxford, đã dùng say"),
            ("uk_audio", "Không có audio Mỹ, đã dùng audio Anh"),
            ("no_image", "Dùng ảnh mặc định"),
            ("no_phon", "Không lấy được phiên âm"),
        ]
        for key, title in sections:
            if stats[key]:
                lines.append(f"\n{title} ({len(stats[key])}):\n" + ", ".join(stats[key]))
        if stats["failed"]:
            lines.append("\nLỗi:\n" + "\n".join(stats["failed"]))
        showText("\n".join(lines), title="Kết quả thêm từ")

    CollectionOp(parent=mw, op=_work).success(_report).run_in_background()


action = QAction("Thêm từ mới hàng loạt (Oxford)", mw)
action.triggered.connect(run)
mw.form.menuTools.addAction(action)
