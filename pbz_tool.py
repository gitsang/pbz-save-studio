#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Phantom Blade Zero save editor -- read and write the PBZS v3 container.
Supported: view / edit each slot's difficulty, boss death counts (attempt
counts), kill times, and the global death total.

Usage:
  python pbz_tool.py info                                  # save overview + boss records
  python pbz_tool.py info --slot ManualSave17              # just one slot
  python pbz_tool.py set-difficulty 3                      # change difficulty (0 Handicapped, 1 Easy, 2 Normal, 3 Hard, 4 Nightmare)
  python pbz_tool.py set-boss GuiChai --diff 3 --deaths 0  # set a boss's death count at that difficulty to 0
  python pbz_tool.py set-boss GuiChai --diff 3 --time 1:35.200   # change the best kill time
  python pbz_tool.py set-boss all --diff 3 --deaths 0      # batch: every boss at that difficulty
  python pbz_tool.py set-total-deaths 0                    # global death total (PBZDeathMeta)
  python pbz_tool.py move-records --from 1 --to 3          # re-key one difficulty's records onto another
  python pbz_tool.py export --out dump/                    # export every slot as JSON
  python pbz_tool.py apply --in dump/                      # write edited JSON back

Every write backs up the original, validates the new file, then replaces atomically.
Always fully quit the game and Steam first.
"""
import argparse
import ctypes
import datetime
import json
import os
import re
import shutil
import struct
import subprocess
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HERE = os.path.dirname(os.path.abspath(__file__))


def app_dir():
    """After packaging as an exe, keep config and caches next to the exe."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return HERE


APP_DIR = app_dir()
KEY_CACHE = os.path.join(APP_DIR, "pbz_aes_key.txt")
OODLE_CFG = os.path.join(APP_DIR, "oodle_path.txt")
DIFF_NAMES = {0: "Handicapped", 1: "Easy", 2: "Normal", 3: "Hard", 4: "Nightmare"}
OODLE_NAMES = ["oo2core_9_win64.dll", "oo2core_8_win64.dll", "oo2core_7_win64.dll",
               "oo2core_6_win64.dll", "oo2core_5_win64.dll"]


def steam_libraries():
    """Locate every Steam library root on this machine."""
    cands = []
    try:
        import winreg
        for hive, key in ((winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                          (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    cands.append(winreg.QueryValueEx(k, "SteamPath")[0])
            except OSError:
                pass
    except ImportError:
        pass
    cands += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam",
              r"C:\Steam", r"D:\Steam", r"E:\Steam", r"G:\Steam", r"Z:\media\game\steam"]
    out, seen = [], set()
    for r in cands:
        if not r or not os.path.isdir(r):
            continue
        r = os.path.normpath(r)
        if r.lower() in seen:
            continue
        seen.add(r.lower())
        out.append(r)
        vdf = os.path.join(r, r"steamapps\libraryfolders.vdf")
        if os.path.exists(vdf):
            try:
                txt = open(vdf, encoding="utf-8", errors="ignore").read()
                for m in re.finditer(r'"path"\s*"([^"]+)"', txt):
                    p = os.path.normpath(m.group(1).replace("\\\\", "\\"))
                    if os.path.isdir(p) and p.lower() not in seen:
                        seen.add(p.lower())
                        out.append(p)
            except OSError:
                pass
    return out


def _oodle_in_dir(d):
    """在某个目录里找 oo2core*.dll（只看这一层）"""
    try:
        with os.scandir(d) as it:
            for e in it:
                n = e.name.lower()
                if e.is_file() and n.startswith("oo2core") and n.endswith(".dll"):
                    return e.path
    except OSError:
        pass
    return None


def _quick_probe(game_dir):
    """只查 UE 的 3 个标准位置，快（每个游戏最多 3 次目录列举）"""
    p = _oodle_in_dir(game_dir)
    if p:
        return p
    for sub in (os.path.join("Binaries", "Win64"),
                os.path.join("Engine", "Binaries", "ThirdParty", "Oodle")):
        p = _oodle_in_dir(os.path.join(game_dir, sub))
        if p:
            return p
    # 有些游戏把可执行放在 <Game>/<Project>/Binaries/Win64
    try:
        with os.scandir(game_dir) as it:
            subs = [e.path for e in it if e.is_dir()][:12]
    except OSError:
        return None
    for sub in subs:
        p = _oodle_in_dir(os.path.join(sub, "Binaries", "Win64"))
        if p:
            return p
    return None


def _extra_game_roots():
    """非 Steam 平台的常见安装位置：Epic / Xbox / WeGame / 各盘符根目录"""
    outs = []
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            outs.append(os.path.join(base, "Epic Games"))
            outs.append(os.path.join(base, "WeGame"))
            outs.append(os.path.join(base, "XboxGames"))
    for d in "CDEFGH":
        outs.append(f"{d}:\\XboxGames")
        outs.append(f"{d}:\\WeGame")
        outs.append(f"{d}:\\Games")
    return [o for o in outs if os.path.isdir(o)]


def _game_roots():
    """从存档路径和 PBZ.exe 反推游戏根目录（兼容 WeGame/自定义安装）"""
    roots = []
    try:
        sp = os.path.abspath(find_sav())
        d = os.path.dirname(sp)
        for _ in range(8):
            if os.path.isdir(os.path.join(d, "ProjectPBZ")) or os.path.basename(d).lower() == "pbz":
                roots.append(d)
                break
            nd = os.path.dirname(d)
            if nd == d:
                break
            d = nd
    except Exception:
        pass
    try:
        e = os.path.dirname(os.path.abspath(find_exe()))
        roots += [e, os.path.dirname(e), os.path.dirname(os.path.dirname(e))]
    except Exception:
        pass
    seen, out = set(), []
    for r in roots:
        if r and os.path.isdir(r) and r.lower() not in seen:
            seen.add(r.lower())
            out.append(r)
    return out


_SKIP_DIRS = {"content", "paks", "movies", "audio", "saved", "config", "logs",
              "intermediate", "derivedatacache", "cache", "shaders"}


def _scan_tree(root, max_depth=4, limit=6000):
    """在游戏目录里限深找 oo2core*.dll，跳过 Content/Paks 这类大目录"""
    root = os.path.abspath(root)
    base = root.rstrip("\\").count(os.sep)
    n = 0
    for dirpath, dirnames, filenames in os.walk(root):
        n += 1
        if n > limit:
            return None
        if dirpath.rstrip("\\").count(os.sep) - base >= max_depth:
            dirnames[:] = []
        dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
        for name in OODLE_NAMES:
            if name in filenames:
                return os.path.join(dirpath, name)
        low = {f.lower(): f for f in filenames}
        for f in low:
            if f.startswith("oo2core") and f.endswith(".dll"):
                return os.path.join(dirpath, low[f])
    return None


def find_oodle(explicit=None, ask=True):
    for p in (explicit, os.environ.get("OODLE_DLL")):
        if p and os.path.exists(p):
            return p
    for d in (APP_DIR, os.path.dirname(os.path.abspath(sys.executable))):   # exe 同目录最省事
        p = _oodle_in_dir(d)
        if p:
            return _remember_oodle(p)
    if os.path.exists(OODLE_CFG):
        try:
            p = open(OODLE_CFG, encoding="utf-8").read().strip()
            if p and os.path.exists(p):
                return p
        except OSError:
            pass
    libs = steam_libraries()
    for lib in libs:                                    # known locations first
        common = os.path.join(lib, "steamapps", "common")
        for game, subs in (("Death Stranding", ("",)),
                           ("PBZ", ("", os.path.join("ProjectPBZ", "Binaries", "Win64")))):
            for sub in subs:
                for n in OODLE_NAMES:
                    p = os.path.join(common, game, sub, n)
                    if os.path.exists(p):
                        return _remember_oodle(p)
    for root in _game_roots():                          # 从游戏自身目录找（WeGame 等）
        p = _scan_tree(root)
        if p:
            return _remember_oodle(p)
    import time as _t
    _deadline = _t.time() + 8.0                         # 最多扫 8 秒，超时就去问用户
    for lib in libs:                                    # 扫每个已装游戏（UE 常见布局）
        common = os.path.join(lib, "steamapps", "common")
        try:
            dirs = [e.path for e in os.scandir(common) if e.is_dir()]
        except OSError:
            continue
        for d in dirs:
            if _t.time() > _deadline:
                break
            p = _quick_probe(d)
            if p:
                return _remember_oodle(p)
    for base in _extra_game_roots():                    # Epic / Xbox / WeGame 等
        try:
            subs = [e.path for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        # 根目录本身也可能是游戏目录（如 XboxGames 下直接是游戏）
        for d in [base] + subs:
            if _t.time() > _deadline:
                break
            p = _quick_probe(d)
            if p:
                return _remember_oodle(p)
    if not ask:
        return None
    p = _ask_dll()
    if p and os.path.exists(p):
        return _remember_oodle(p)
    raise RuntimeError(
        "Could not find oo2core_*_win64.dll (the Oodle decompression library).\n\n"
        "It ships with your own game install, e.g.:\n"
        "  <game dir>\\PBZ\\ProjectPBZ\\Binaries\\Win64\\oo2core_9_win64.dll\n"
        "  ...\\steamapps\\common\\PBZ\\ProjectPBZ\\Binaries\\Win64\\\n\n"
        "Easiest fix: copy any oo2core_*_win64.dll next to this exe\n"
        "(same folder) and restart - it will be picked up automatically.\n\n"
        "You can also pick it in the file dialog, or write the path into oodle_path.txt.")


def _localize_oodle(p):
    """把从别的游戏借到的 DLL 复制一份到程序目录，之后即使那个游戏被卸载也能用。
    仅在本机复制，不随程序分发。"""
    try:
        src = os.path.abspath(p)
        if os.path.dirname(src).lower() == os.path.abspath(APP_DIR).lower():
            return src
        dst = os.path.join(APP_DIR, os.path.basename(src))
        if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(src):
            import shutil
            shutil.copy2(src, dst)
        ctypes.WinDLL(dst)          # 复制出来能加载才用
        return dst
    except Exception:
        return os.path.abspath(p)


def scan_oodle_candidates(limit=10, budget=8.0):
    """列出本机可用的 oo2core 候选，供向导选择。返回 [{"path","where"}]"""
    import time as _t
    out, seen = [], set()

    def add(p, where):
        if not p or p in seen:
            return
        try:
            if not os.path.isfile(p):
                return
        except OSError:
            return
        seen.add(p)
        out.append({"path": p, "where": where})

    for d, where in ((APP_DIR, "local"), (os.path.dirname(os.path.abspath(sys.executable)), "local")):
        add(_oodle_in_dir(d), where)

    for root in _game_roots():
        p = _scan_tree(root)
        if p:
            add(p, "game")

    deadline = _t.time() + budget
    for lib in steam_libraries():
        common = os.path.join(lib, "steamapps", "common")
        if not os.path.isdir(common):
            continue
        try:
            dirs = [e for e in os.scandir(common) if e.is_dir()]
        except OSError:
            continue
        for e in dirs:
            if _t.time() > deadline or len(out) >= limit:
                return out
            p = _quick_probe(e.path)
            if p:
                add(p, e.name)

    for base in _extra_game_roots():
        try:
            subs = [e for e in os.scandir(base) if e.is_dir()]
        except OSError:
            continue
        for e in [base] + subs:
            if _t.time() > deadline or len(out) >= limit:
                return out
            name = os.path.basename(getattr(e, "path", e))
            p = _quick_probe(getattr(e, "path", e))
            if p:
                add(p, name)
    return out


def _remember_oodle(p):
    p = _localize_oodle(p)
    try:
        with open(OODLE_CFG, "w", encoding="utf-8") as f:
            f.write(p)
    except OSError:
        pass
    return p


def _native_open_dialog(pattern, title):
    """不依赖 tkinter 的原生文件选择框（打包成 --windowed 也能用）"""
    try:
        import ctypes
        from ctypes import wintypes as wt

        class OPENFILENAMEW(ctypes.Structure):
            _fields_ = [("lStructSize", wt.DWORD), ("hwndOwner", wt.HWND),
                        ("lpstrFilter", wt.LPCWSTR), ("lpstrCustomFilter", wt.LPWSTR),
                        ("nMaxCustFilter", wt.DWORD), ("nFilterIndex", wt.DWORD),
                        ("lpstrFile", wt.LPWSTR), ("nMaxFile", wt.DWORD),
                        ("lpstrFileTitle", wt.LPWSTR), ("nMaxFileTitle", wt.DWORD),
                        ("lpstrInitialDir", wt.LPCWSTR), ("lpstrTitle", wt.LPCWSTR),
                        ("Flags", wt.DWORD), ("nFileOffset", wt.WORD),
                        ("nFileExtension", wt.WORD), ("lpstrDefExt", wt.LPCWSTR),
                        ("lCustData", wt.LPARAM), ("lpfnHook", wt.LPVOID),
                        ("lpTemplateName", wt.LPCWSTR), ("pvReserved", wt.LPVOID),
                        ("dwReserved", wt.DWORD), ("FlagsEx", wt.DWORD)]

        buf = ctypes.create_unicode_buffer(32768)
        filt = ctypes.create_unicode_buffer(
            f"Oodle 库 ({pattern})\0{pattern}\0所有文件 (*.*)\0*.*\0\0", 4096)
        ofn = OPENFILENAMEW()
        ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
        ofn.lpstrFilter = ctypes.cast(filt, wt.LPCWSTR)
        ofn.lpstrFile = ctypes.cast(buf, wt.LPWSTR)
        ofn.nMaxFile = 32768
        ofn.lpstrTitle = title
        ofn.Flags = 0x00001000 | 0x00000800 | 0x00000008   # 文件/路径必须存在、不切换目录
        if ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn)):
            return buf.value
    except Exception:
        pass
    return None


def _ask_dll():
    p = _native_open_dialog("oo2core*.dll",
                            "选择 oo2core_*_win64.dll（在你的游戏目录里，如 ProjectPBZ\\Binaries\\Win64）")
    if p:
        return p
    try:
        import tkinter as tk
        from tkinter import filedialog
        r = tk.Tk()
        r.withdraw()
        r.attributes("-topmost", True)
        p = filedialog.askopenfilename(
            title="Select oo2core_*_win64.dll (present in any Unreal Engine game directory)",
            filetypes=[("Oodle library", "oo2core*.dll"), ("DLL", "*.dll")])
        r.destroy()
        return p
    except Exception:
        return None


class Oodle:
    def __init__(self, path=None):
        self.path = find_oodle(path)
        self.lib = ctypes.WinDLL(self.path)
        d = self.lib.OodleLZ_Decompress
        d.restype = ctypes.c_ssize_t
        d.argtypes = [ctypes.c_char_p, ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_ssize_t,
                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t,
                      ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t, ctypes.c_int]
        c = self.lib.OodleLZ_Compress
        c.restype = ctypes.c_ssize_t
        c.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_int,
                      ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
        self._d, self._c = d, c

    def decompress(self, buf, raw_size):
        out = ctypes.create_string_buffer(raw_size)
        n = self._d(buf, len(buf), ctypes.cast(out, ctypes.c_void_p), raw_size,
                    1, 0, 0, None, 0, None, None, None, 0, 3)
        if n <= 0:
            raise RuntimeError("Oodle decompression failed")
        return out.raw[:n]

    def compress(self, raw, level=4):
        out = ctypes.create_string_buffer(len(raw) + len(raw) // 2 + 4096)
        n = self._c(8, raw, len(raw), ctypes.cast(out, ctypes.c_void_p), level,
                    None, None, None, None, 0)  # compressor 8 = Kraken
        if n <= 0:
            raise RuntimeError("Oodle compression failed")
        return out.raw[:n]


# ---------------------------------------------------------------- key
def find_exe():
    for lib in steam_libraries():
        c = os.path.join(lib, r"steamapps\common\PBZ\platform\steam\PBZ.exe")
        if os.path.exists(c):
            return c
    raise RuntimeError("Could not find PBZ.exe (the game executable); make sure Phantom Blade Zero is installed")


def derive_key(exe_path, save_buf):
    if os.path.exists(KEY_CACHE):
        k = bytes.fromhex(open(KEY_CACHE).read().strip())
        if _try_open_dir(save_buf, k):
            return k
    with open(exe_path, "rb") as f:
        exe = f.read()
    anchor = "sealed but block is PLAINTEXT".encode("utf-16-le")
    i = exe.find(anchor)
    if i < 0:
        raise RuntimeError("Could not find the key anchor in the game executable; the game may have been updated")
    for delta in range(len(anchor), len(anchor) + 8192):
        base = i + delta
        if base + 64 > len(exe):
            break
        m = exe[base:base + 64]
        k = bytes(a ^ b for a, b in zip(m[:32], m[32:]))
        if _try_open_dir(save_buf, k):
            open(KEY_CACHE, "w").write(k.hex())
            return k
    raise RuntimeError("Key derivation failed; the game may have been updated")


def _try_open_dir(save_buf, key):
    if len(save_buf) < 12:
        return False
    size = struct.unpack_from("<I", save_buf, 8)[0]
    b = save_buf[12:12 + size]
    if len(b) < 36:
        return False
    try:
        AESGCM(key).decrypt(b[8:20], b[36:] + b[20:36], None)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- container
class Slot:
    def __init__(self, name, algo, flag, raw_size, comp, oodle=None):
        self.name, self.algo, self.flag, self.raw_size, self.comp = name, algo, flag, raw_size, comp
        self.oodle = oodle
        self.raw = None      # decompressed bytes
        self.data = None     # json dict
        self.dirty = False

    def bytes(self):
        if self.raw is None:
            self.raw = self.oodle.decompress(self.comp, self.raw_size)
        return self.raw

    @property
    def json(self):
        if self.data is None:
            self.data = json.loads(self.bytes().decode("utf-8"))
        return self.data

    def mark(self):
        self.dirty = True


class SaveFile:
    def __init__(self, path, oodle):
        self.path, self.oodle = path, oodle
        self.buf = open(path, "rb").read()
        if self.buf[:4] != b"PBZS":
            raise RuntimeError("Not a PBZS save file")
        self.ver, self.flags = self.buf[4], self.buf[5]
        self.key = derive_key(find_exe(), self.buf)
        self.slots = []
        self._read()

    def _read(self):
        buf = self.buf
        count = struct.unpack_from("<H", buf, 6)[0]
        dsize = struct.unpack_from("<I", buf, 8)[0]
        self.header = buf[:12]
        db = buf[12:12 + dsize]
        dpt = AESGCM(self.key).decrypt(db[8:20], db[36:] + db[20:36], None)
        self.dir_prefix = dpt[:12]
        p = 12
        recs = []
        for _ in range(count):
            nlen = struct.unpack_from("<H", dpt, p)[0]; p += 2
            name = dpt[p:p + nlen].decode("utf-8"); p += nlen
            algo, flag = dpt[p], dpt[p + 1]; p += 2
            raw_size, off, bsize = struct.unpack_from("<III", dpt, p); p += 12
            recs.append((name, algo, flag, raw_size, off, bsize))
        self.tail = dpt[p:]
        base = 12 + dsize
        for name, algo, flag, raw_size, off, bsize in recs:
            blk = buf[base + off: base + off + bsize]
            pt = AESGCM(self.key).decrypt(blk[8:20], blk[36:] + blk[20:36], None)
            sl = Slot(name, algo, flag, raw_size, pt, self.oodle)
            sl.blk = blk          # untouched ciphertext block, reused verbatim when unmodified
            self.slots.append(sl)

    def get(self, name):
        for s in self.slots:
            if s.name == name:
                return s
        return None

    # ---- write
    def save(self, out_path):
        blocks, recs, off = [], [], 0
        for s in self.slots:
            if s.dirty:
                raw = json.dumps(s.json, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                s.raw = raw
            else:
                raw = s.bytes()
            if s.dirty or not getattr(s, "blk", None):
                comp = self.oodle.compress(raw) if s.dirty else s.comp
                nonce = os.urandom(12)
                ct = AESGCM(self.key).encrypt(nonce, comp, None)
                body, tag = ct[:-16], ct[-16:]
                blk = b"PBZS" + bytes([1, 1, 0, 0]) + nonce + tag + body
            else:
                blk = s.blk
            recs.append((s.name, s.algo, s.flag, len(raw), off, len(blk)))
            blocks.append(blk)
            off += len(blk)
        dpt = bytearray(self.dir_prefix)
        for name, algo, flag, raw_size, o, bsize in recs:
            nb = name.encode("utf-8")
            dpt += struct.pack("<H", len(nb)) + nb + bytes([algo, flag]) + struct.pack("<III", raw_size, o, bsize)
        dpt += self.tail
        nonce = os.urandom(12)
        ct = AESGCM(self.key).encrypt(nonce, bytes(dpt), None)
        dblk = b"PBZS" + bytes([1, 1, 0, 0]) + nonce + ct[-16:] + ct[:-16]
        header = self.header[:6] + struct.pack("<H", len(recs)) + struct.pack("<I", len(dblk))
        data = header + dblk + b"".join(blocks)
        tmp = out_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        SaveFile(tmp, self.oodle)  # integrity check
        os.replace(tmp, out_path)

    def backup(self):
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        dst = f"{self.path}.bak-{ts}"
        shutil.copy2(self.path, dst)
        return dst


def find_sav():
    hits = []
    for r in steam_libraries():
        base = os.path.join(r, r"steamapps\common\PBZ\ProjectPBZ\Saved\SaveGames\Steam")
        if os.path.isdir(base):
            for d in os.listdir(base):
                p = os.path.join(base, d, "PBZSaveGame.sav")
                if os.path.exists(p):
                    hits.append(p)
    if hits:
        return max(hits, key=lambda x: os.path.getmtime(x))
    raise RuntimeError("PBZSaveGame.sav not found; run the game once, or pass --sav")


def ensure_game_closed():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq PBZ.exe"], capture_output=True)
        out = (r.stdout or b"").decode("utf-8", "ignore") + (r.stdout or b"").decode("gbk", "ignore")
        if "PBZ.exe" in out or "pbz.exe" in out.lower():
            sys.exit("The game is running. Fully quit the game (and Steam) first.")
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------- helpers
def fmt_ms(ms):
    if not ms:
        return "-"
    ms = int(ms)
    return f"{ms // 60000}:{ms % 60000 / 1000:06.3f}"


def parse_ms(t):
    if t is None:
        return None
    t = str(t).strip()
    if ":" in t:
        m, s = t.split(":")
        return int((int(m) * 60 + float(s)) * 1000)
    v = float(t)
    return int(v * 1000) if v < 10000 else int(v)


def boss_name(key):
    """Load boss_names.json (next to the script/exe); fall back to the internal key."""
    global _BN
    try:
        _BN
    except NameError:
        _BN = None
    if _BN is None:
        p = os.path.join(APP_DIR, "boss_names.json")
        try:
            _BN = json.load(open(p, encoding="utf-8"))
        except Exception:
            _BN = {}
    n = _BN.get(key) or {}
    return n.get("cn") or key


def boss_keys(slot):
    return (slot.json.get("BossRecord") or {})


def rec_key(cycle, diff):
    return f"{cycle}_{diff}"


def slot_diff(slot):
    return (slot.json.get("PBZGameSystem") or {}).get("DifficultModeByte")


def pick_slot(sf, name):
    if name:
        s = sf.get(name)
        if not s:
            sys.exit(f"No slot named {name}; available: {', '.join(x.name for x in sf.slots)}")
        return s
    adv = sf.get("__Advanced__")
    last = None
    if adv:
        last = adv.json.get("LastContinueSlot")
    if last and sf.get(last):
        return sf.get(last)
    autos = [s for s in sf.slots if s.name.startswith(("AutoSave", "ManualSave"))]
    return autos[-1] if autos else sf.slots[0]


# ---------------------------------------------------------------- commands
def cmd_info(sf, args):
    print(f"Save: {sf.path}")
    print(f"Container: PBZS v{sf.ver}  slots {len(sf.slots)}  size {len(sf.buf):,} bytes\n")
    hdr = f"{'Slot':<14}{'Difficulty':<20}{'Cycle':<5}{'Playtime':<11}{'Deaths':<6}{'Days':<5}{'Saved':<10}"
    print(hdr); print("-" * len(hdr) * 1)
    for s in sf.slots:
        if s.name.startswith("__"):
            continue
        g = s.json.get("PBZGameSystem") or {}
        d = g.get("DifficultModeByte")
        gt = g.get("HasGameTime") or 0
        print(f"{s.name:<14}{DIFF_NAMES.get(d, d)!s:<20}{g.get('CycleCount', 0):<6}"
              f"{gt // 3600}h{gt % 3600 // 60:02d}m{'':<5}{(s.json.get('PBZDeathMeta') or {}).get('DiedTimes', '-'):<6}"
              f"{(s.json.get('Player') or {}).get('RemainingDays', '-'):<5}{g.get('DateTimeString', '')[-8:]:<10}")
    adv = sf.get("__Advanced__")
    if adv:
        a = adv.json
        print(f"\nGlobal (__Advanced__): last continued={a.get('LastContinueSlot')}  "
              f"achievements unlocked={len((sf.get('__Achievements__').json.get('UnlockedIds') if sf.get('__Achievements__') else []) or [])}")

    slot = pick_slot(sf, args.slot)
    print(f"\n=== Boss records for {slot.name} (difficulty {DIFF_NAMES.get(slot_diff(slot))}) ===")
    print(f"{'Boss':<38}{'Difficulty':<12}{'Attempts':<6}{'Kills':<6}{'Deaths':<6}{'Best time':<10}")
    allrecs = []
    for bname, v in boss_keys(slot).items():
        for k, r in (v.get("Records") or {}).items():
            try:
                cycle, diff = k.split("_")
            except ValueError:
                cycle, diff = "0", k
            att, kil = r.get("AttemptCount", 0), r.get("KillCount", 0)
            allrecs.append((bname, int(diff), att, kil, r.get("BestTimeMs")))
    for bname, diff, att, kil, bt in sorted(allrecs, key=lambda x: (-x[1], x[0])):
        label = boss_name(bname)
        print(f"{label:<38}{DIFF_NAMES.get(diff, diff)!s:<12}{att:<6}{kil:<6}{max(att - kil, 0):<6}{fmt_ms(bt):<10}")
    print(f"\nTotal {len(allrecs)} records; current slot death total = {(slot.json.get('PBZDeathMeta') or {}).get('DiedTimes')}")

    if adv:
        ar = adv.json.get("BossRecord") or {}
        n = sum(len(v.get("Records") or {}) for v in ar.values())
        print(f"Global career records (__Advanced__.BossRecord): {len(ar)} bosses / {n} records")


def cmd_export(sf, args):
    os.makedirs(args.out, exist_ok=True)
    for s in sf.slots:
        p = os.path.join(args.out, s.name.replace("/", "_") + ".json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(s.json, f, ensure_ascii=False, indent=1)
    print(f"Exported {len(sf.slots)} slots to {args.out}")


def cmd_apply(sf, args):
    n = 0
    for s in sf.slots:
        p = os.path.join(args.input, s.name.replace("/", "_") + ".json")
        if os.path.exists(p):
            s.data = json.load(open(p, encoding="utf-8"))
            s.dirty = True
            n += 1
    if not n:
        sys.exit("No usable slot JSON in that directory")
    ensure_game_closed()
    bak = sf.backup()
    sf.save(sf.path)
    print(f"Wrote back {n} slots; original backed up to: {bak}")


def _write(sf, changed, dry):
    if not changed:
        print("Nothing to change.")
        return
    if dry:
        print("(dry-run, nothing written)")
        return
    ensure_game_closed()
    bak = sf.backup()
    sf.save(sf.path)
    print(f"Done. Original backed up to: {bak}")


def cmd_set_difficulty(sf, args):
    target = args.slots
    n = 0
    for s in sf.slots:
        if s.name.startswith("__") or "PBZGameSystem" not in s.json:
            continue
        if target != "all" and s.name not in target:
            continue
        old = s.json["PBZGameSystem"].get("DifficultModeByte")
        s.json["PBZGameSystem"]["DifficultModeByte"] = args.value
        s.mark(); n += 1
        print(f"{s.name}: {DIFF_NAMES.get(old, old)} -> {DIFF_NAMES.get(args.value, args.value)}")
    _write(sf, n, args.dry_run)


def cmd_set_boss(sf, args):
    want = args.match.lower()
    touched = 0
    for s in sf.slots:
        if args.slots != "all" and s.name not in args.slots:
            continue
        recs = s.json.get("BossRecord") or {}
        for bname, v in recs.items():
            if want != "all" and want not in bname.lower():
                continue
            for k, r in list((v.get("Records") or {}).items()):
                diff = k.split("_")[-1] if "_" in k else k
                if args.diff is not None and diff != str(args.diff):
                    continue
                old = dict(r)
                if args.attempts is not None:
                    r["AttemptCount"] = args.attempts
                if args.kills is not None:
                    r["KillCount"] = args.kills
                if args.deaths is not None:
                    r["AttemptCount"] = r.get("KillCount", 0) + args.deaths
                if args.time is not None:
                    r["BestTimeMs"] = parse_ms(args.time)
                if r != old:
                    s.mark(); touched += 1
                    print(f"{s.name} / {bname} / {k}: {old} -> {r}")
    _write(sf, touched, args.dry_run)


def cmd_set_total_deaths(sf, args):
    n = 0
    for s in sf.slots:
        dm = s.json.get("PBZDeathMeta")
        if not dm:
            continue
        dm["DiedTimes"] = args.value
        g = s.json.get("PBZGameSystem") or {}
        if args.reset_cycle and "CycleStartDiedTimes" in g:
            g["CycleStartDiedTimes"] = args.value
        s.mark(); n += 1
    _write(sf, n, args.dry_run)


def cmd_move_records(sf, args):
    n = 0
    for s in sf.slots:
        recs = s.json.get("BossRecord") or {}
        for bname, v in recs.items():
            rs = v.get("Records") or {}
            for k in list(rs.keys()):
                if k.endswith(f"_{args.src}"):
                    nk = k[: -len(str(args.src))] + str(args.dst)
                    rs[nk] = rs.pop(k); n += 1
                    print(f"{s.name} / {bname}: {k} -> {nk}")
        if n:
            s.mark()
    _write(sf, n, args.dry_run)


def main():
    ap = argparse.ArgumentParser(description="Phantom Blade Zero save editor (PBZS v3)")
    ap.add_argument("--sav", default=None)
    ap.add_argument("--oodle", default=None)
    ap.add_argument("--dry-run", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("info"); p.add_argument("--slot", default=None)
    p = sub.add_parser("export"); p.add_argument("--out", required=True)
    p = sub.add_parser("apply"); p.add_argument("--in", dest="input", required=True)

    p = sub.add_parser("set-difficulty")
    p.add_argument("value", type=int, choices=[0, 1, 2, 3, 4])
    p.add_argument("--slots", default="all", nargs="+")

    p = sub.add_parser("set-boss")
    p.add_argument("match", help="Substring of a boss name, or all")
    p.add_argument("--diff", type=int, default=None, help="Only change records at this difficulty (1/2/3)")
    p.add_argument("--attempts", type=int)
    p.add_argument("--kills", type=int)
    p.add_argument("--deaths", type=int, help="Deaths = attempts - kills")
    p.add_argument("--time", help="Best time, e.g. 1:35.200 or milliseconds")
    p.add_argument("--slots", default="all", nargs="+")

    p = sub.add_parser("set-total-deaths")
    p.add_argument("value", type=int)
    p.add_argument("--reset-cycle", action="store_true")

    p = sub.add_parser("move-records")
    p.add_argument("--from", dest="src", type=int, required=True)
    p.add_argument("--to", dest="dst", type=int, required=True)

    args = ap.parse_args()
    oo = Oodle(args.oodle)
    sf = SaveFile(args.sav or find_sav(), oo)
    {"info": cmd_info, "export": cmd_export, "apply": cmd_apply,
     "set-difficulty": cmd_set_difficulty, "set-boss": cmd_set_boss,
     "set-total-deaths": cmd_set_total_deaths, "move-records": cmd_move_records}[args.cmd](sf, args)


if __name__ == "__main__":
    main()
