"""VRChat 自動釣魚工具 (Fish & Ships) — 重構版

重點修正 / 改進
---------------
1. 偵測核心全面改為「色偏穩健」：
   - 倒計時條用幾何 + 藍色通道優勢判定，深灰段以「相對藍色的亮度/飽和」驗證，
     不再使用會吃掉整個畫面的絕對灰階色帶。
   - 驚嘆號用「相對色相差」(ΔH) 判定，配合多尺度二值遮罩模板比對。
2. 修正幾何矛盾（原本搜尋框永遠小於模板高度，收杆分支不可達）。
3. 識別區域存檔 / 讀檔；有記錄直接用，沒有才提示截取。
4. 截取預覽只抓 VRChat 畫面（PrintWindow 主要，螢幕備援），不會混入其他視窗。
5. 所有 Tk 操作移到主執行緒（queue + after 輪詢），消除跨執行緒崩潰。
6. 所有時間參數皆可在 UI 即時修改並立即生效。

單獨跑自我驗證：  python n0VAFT4FNS.py --selftest
"""
import argparse
import ctypes
import ctypes.wintypes
import json
import os
import queue
import sys
import threading
import time

import cv2
import numpy as np
from pythonosc.udp_client import SimpleUDPClient

try:
    import mss
except ImportError:                                    # 僅在完全沒有 mss 時才不提供降級截圖
    mss = None

try:
    import psutil
except ImportError:
    psutil = None

try:
    import win32gui
    import win32process
    import win32ui
    HAS_WIN32 = True
except ImportError:
    HAS_WIN32 = False

# 擷取順序：PrintWindow（無視遮擋，預設）→ mss（主要備援）→ DXGI（最後備援）。
# PrintWindow 直接讀取視窗的渲染輸出，因此「被其他程式蓋住」不影響；
# mss / DXGI 則遵守 WDA_EXCLUDEFROMCAPTURE，不會拍到本工具視窗，
# 但它們只能拍「螢幕上看得到的東西」，被完全遮擋就失效。
try:
    from windows_capture import DxgiDuplicationSession
    HAS_DXGI = True
except Exception:
    HAS_DXGI = False

try:
    import tkinter as tk
    from tkinter import messagebox, scrolledtext, filedialog
    from PIL import Image, ImageTk
    HAS_TK = True
except ImportError:
    HAS_TK = False


def _detect_system_lang():
    """偵測 Windows 系統語言，回傳 'zh_cn' / 'zh_tw' / 'en' / 'ja' 中一個。

    若偵測到的語言不在支援清單內，預設回傳 'en'（英文）。
    """
    try:
        import ctypes
        windll = ctypes.windll.kernel32
        lid = windll.GetUserDefaultUILanguage()
        prim = lid & 0x3FF
        sub = lid >> 10
        if prim == 0x04:
            if sub == 0x04:
                return "zh_tw"
            return "zh_cn"
        if prim == 0x11:
            return "ja"
        return "en"
    except Exception:
        return "en"


# ------------------------------------------------------------------ 常數
VERSION = "1.9.2"
APP_TITLE = f"VRChat AutoFish Tool for Fish&Ships v{VERSION}"
# 主視窗尺寸：上方控制項 + 下方監控畫面佔滿剩餘空間。
# 預設值即「最小可用」尺寸，文字不會被截斷，監控畫面也夠大看得清。
WIN_W, WIN_H = 960, 600
MIN_W, MIN_H = 600, 500

# ------------------------------------------------------------------ 多語言
LANGUAGES = {
    "zh_cn": {
        "app_title": APP_TITLE,
        "waiting": "等待 VRChat 畫面…",
        "log_title": "運行日誌",
        "log_clear": "🗑️ 清空日誌",
        "log_save": "💾 儲存日誌",
        "log_pause": "⏸️ 暫停",
        "log_resume": "▶️ 繼續",
        "dump_frame": "📸 存圖除錯（僅限開發者）",
        "lang": "語言",
        "not_running": "未啟用 (F3 切換)",
        "running": "已啟用 (F3 切換)",
        "params": "參數設定",
        "cast_hold": "拋竿蓄力(秒)",
        "click_hold": "點擊按住(秒)",
        "reel_wait": "收杆→入庫(秒)",
        "store_wait": "入庫→再拋(秒)",
        "retry_timeout": "等條出現(秒)",
        "lost_grace": "條消失判定(秒)",
        "max_retry": "最大重試次數",
        "confirm_frames": "確認幀數",
        "match_threshold": "匹配門檻",
        "search_timeout": "搜索超時停用(秒)",
        "recast_delay": "重拋前等待(秒)",
        "desat_sens": "去飽和靈敏度",
        "slant_tol": "傾斜容差(倍)",
        "quick": "快速操作",
        "select_roi": "✂️ 框選區域",
        "clear_roi": "🗑️ 清除已保存區域",
        "mode": "識別模式",
        "mode_auto": "🌐 自動",
        "mode_manual": "✂️ 手動",
        "mode_hint": "🌐 自動：全屏搜尋倒計時條 | ✂️ 手動：僅偵測框選區域",
        "mode_hint_auto": "🌐 自動模式：全屏搜尋倒計時條；解析度愈高愈耗效能，建議改用手動框選縮小範圍。",
        "mode_hint_manual": "✂️ 手動模式：僅偵測框選區域。範圍愈小愈流暢——限制框在倒計時條可能出現的區域，但保留視角與浮標移動的冗餘量，並盡量縮小。",
        "input_mode": "操作模式",
        "input_mode_osc": "🎛️ OSC（預設）",
        "input_mode_mouse": "🖱️ 模擬左鍵",
        "input_mode_hint_auto": "OSC：送出 /input/UseRight，需在 VRChat 開啟 OSC。",
        "input_mode_hint_mouse": "模擬左鍵：直接送出滑鼠點擊，不需 OSC，但會佔用實體滑鼠。",
        "flow": "偵測流程",
        "flow_bar": "⏱️ 倒計時條流程（預設）",
        "flow_glyph": "❗ 只等 !! 流程",
        "flow_bar_desc": "倒計時條流程：拋竿 → 等條出現 → 監視條上方的 !! → 收杆 → 入庫 → 重拋。條是主要訊號，速度較慢但較穩。",
        "flow_glyph_desc": "只等 !! 流程：拋竿 → 直接等 !! 出現就立刻收杆 → 入庫 → 重拋。不依賴條，反應最快，但對畫面上其他暖色物件較敏感。",
        "flow_note": "兩者互斥；任一時刻偵測到 !! 一律優先收杆，收杆後回到當前流程。",
        "params_hint": "⏱ 參數修改後立即生效（灰色參數名表示目前流程用不到）。",
        "identify_tip": "一直無法識別時，可嘗試重新框選，或更換識別框內的場景／視角與天氣。",
        "roi_reselect_tip": "建議重新框選或變更選區內畫面，把浮標上方的倒計時條和可能出現 !! 的區域完整框進去。",
        "input_mode_hint_mouse": "模擬左鍵：直接送出滑鼠點擊，不需 OSC，但會佔用實體滑鼠。",
        "log_input_mode_osc": "🎛️ 已切換為「OSC」：送出 /input/UseRight。",
        "log_input_mode_mouse": "🖱️ 已切換為「模擬左鍵」：直接送出滑鼠點擊。",
        "source": "擷取來源",
        "source_printwindow": "✨ PrintWindow",
        "source_screen": "🖥️ 螢幕",
        "source_hint": "PrintWindow 無視遮擋，螢幕被蓋住就抓不到",
        "roi_status": "識別區域：（未設定）",
        "roi_auto": "識別區域：全屏自動（不需框選）",
        "roi_manual_set": "識別區域：手動框選（已設定）",
        "roi_manual_none": "識別區域：手動框選（尚未設定）",
        "started": "▶ 自動化已啟動",
        "stopped": "⏹ 自動化已停止",
        "template_missing": "缺少模板",
        "template_msg": "請將 {tpl} 放在程式同目錄。",
        "no_vrchat": "請先啟動 VRChat 遊戲。",
        "roi_saved": "✅ 已儲存識別區域",
        "roi_cancel": "已取消框選。",
        "roi_fail": "❌ 框選失敗：無法取得 VRChat 畫面。",
        "no_roi_manual": "手動框選模式需要先設定識別範圍。\n請按「✂️ 框選識別區域」框出範圍，或改用「🌐 全屏自動」。",
        "capture_excluded_on": "✅ 已啟用視窗擷取排除：工具視窗可以和其他程式一起丟到後面，擷取到的仍是純遊戲畫面。",
        "capture_excluded_off": "⚠️ 本系統不支援視窗擷取排除，請勿讓工具視窗蓋住倒計時條。",
        "template_loaded": "✅ 已載入模板 {tpl} ({w}x{h}，{area} 前景像素)",
        "template_fail": "❌ {err}",
        "log_source_printwindow": "✨ 已切換為「PrintWindow」：任何程式蓋住 VRChat 都不影響識別。",
        "log_source_screen": "🖥️ 已切換為「螢幕擷取」：被其他視窗蓋住時可能抓不到。",
        "log_pw_blank": "ℹ️ 本遊戲的 PrintWindow 拿不到畫面（正常現象），已自動改用螢幕擷取；不影響使用。",
        "log_pw_unavailable": "ℹ️ 此環境不支援 PrintWindow，已自動改用螢幕擷取；不影響使用。",
        "log_pw_ok": "✅ PrintWindow 可用：其他程式蓋住 VRChat 也不影響識別。",
        "log_mode_auto": "🌐 已切換為「全屏自動」模式。",
        "log_mode_manual_set": "✂️ 已切換為「手動框選」：只在框選區域內識別。",
        "log_mode_manual_none": "✂️ 已切換為「手動框選」，請按「✂️ 框選識別區域」設定範圍。",
        "monitor": "監控畫面",
        "no_screen": "（無畫面：請確認 VRChat 已開啟且未被其他程式完全遮擋）",
        "default_window_size": "⤴️ 預設窗口大小",
        "debug_window": "🪟 Debug 窗口",
        "restore_default_params": "🔄 恢復預設參數",
        "osc_test": "🎣 手動測試 OSC 左鍵",
        "osc_test_pressed": "🔻 已按住…放開即收杆",
        "params_restored": "參數已恢復為預設值。",
        "roi_custom": "識別區域：X={x}  Y={y}  W={w}  H={h}",
        "self_train": "自訓練（自動微調門檻）",
        "param_export": "📋 導出參數",
        "param_import": "📥 導入參數",
        "param_export_done": "📋 參數已複製到剪貼板（可直接貼給他人）。",
        "param_import_done": "📥 已從剪貼板導入參數。",
        "param_import_fail": "❌ 剪貼板內容不是有效的參數，未做任何變更。",
        "param_import_empty": "❌ 剪貼板是空的。",
        "train_export": "🧠 導出訓練結果",
        "train_export_ok": "🧠 已導出訓練結果：{path}（可直接回報給開發者改進）",
        "train_export_empty": "🧠 尚無訓練資料：請先開啟「自訓練」並實際釣幾次。",
        "train_import": "📥 導入訓練結果",
        "train_import_ok": "🧠 已導入訓練結果：命中 {hits} 筆、未命中 {misses} 筆，門檻調整為 {thr:.2f}",
        "train_import_fail": "❌ 剪貼板內容不是有效的訓練結果，未做任何變更。",
        "train_import_empty": "❌ 剪貼板是空的。請先複製他人提供的訓練結果 JSON。",
        "train_import_badver": "⚠️ 訓練結果來自 v{ver}，與目前 v{cur} 不同；已盡量導入，僅供參考。",
        "train_saved": "🧠 訓練結果已自動儲存（命中 {hits} 筆、未命中 {misses} 筆）。",
        "train_loaded": "🧠 已載入上次儲存的訓練結果（命中 {hits} 筆、未命中 {misses} 筆）。",
    },
    "zh_tw": {
        "app_title": APP_TITLE,
        "waiting": "等待 VRChat 畫面…",
        "log_title": "運行日誌",
        "log_clear": "🗑️ 清空日誌",
        "log_save": "💾 儲存日誌",
        "log_pause": "⏸️ 暫停",
        "log_resume": "▶️ 繼續",
        "dump_frame": "📸 存圖除錯（僅限開發者）",
        "lang": "語言",
        "not_running": "未啟用 (F3 切換)",
        "running": "已啟用 (F3 切換)",
        "params": "參數設定",
        "cast_hold": "拋竿蓄力(秒)",
        "click_hold": "點擊按住(秒)",
        "reel_wait": "收杆→入庫(秒)",
        "store_wait": "入庫→再拋(秒)",
        "retry_timeout": "等條出現(秒)",
        "lost_grace": "條消失判定(秒)",
        "max_retry": "最大重試次數",
        "confirm_frames": "確認幀數",
        "match_threshold": "匹配門檻",
        "search_timeout": "搜索超時停用(秒)",
        "recast_delay": "重拋前等待(秒)",
        "desat_sens": "去飽和靈敏度",
        "slant_tol": "傾斜容差(倍)",
        "quick": "快速操作",
        "select_roi": "✂️ 框選區域",
        "clear_roi": "🗑️ 清除已保存區域",
        "mode": "識別模式",
        "mode_auto": "🌐 自動",
        "mode_manual": "✂️ 手動",
        "mode_hint": "🌐 自動：全屏搜尋倒計時條 | ✂️ 手動：僅偵測框選區域",
        "mode_hint_auto": "🌐 自動模式：全屏搜尋倒計時條；解析度愈高愈耗效能，建議改用手動框選縮小範圍。",
        "mode_hint_manual": "✂️ 手動模式：僅偵測框選區域。範圍愈小愈流暢——限制框在倒計時條可能出現的區域，但保留視角與浮標移動的冗餘量，並盡量縮小。",
        "input_mode": "操作模式",
        "input_mode_osc": "🎛️ OSC（預設）",
        "input_mode_mouse": "🖱️ 模擬左鍵",
        "input_mode_hint_auto": "OSC：送出 /input/UseRight，需在 VRChat 開啟 OSC。",
        "input_mode_hint_mouse": "模擬左鍵：直接送出滑鼠點擊，不需 OSC，但會佔用實體滑鼠。",
        "flow": "偵測流程",
        "flow_bar": "⏱️ 倒計時條流程（預設）",
        "flow_glyph": "❗ 只等 !! 流程",
        "flow_bar_desc": "倒計時條流程：拋竿 → 等條出現 → 監視條上方的 !! → 收杆 → 入庫 → 重拋。條是主要訊號，速度較慢但較穩。",
        "flow_glyph_desc": "只等 !! 流程：拋竿 → 直接等 !! 出現就立刻收杆 → 入庫 → 重拋。不依賴條，反應最快，但對畫面上其他暖色物件較敏感。",
        "flow_note": "兩者互斥；任一時刻偵測到 !! 一律優先收杆，收杆後回到當前流程。",
        "params_hint": "⏱ 參數修改後立即生效（灰色參數名表示目前流程用不到）。",
        "identify_tip": "一直無法識別時，可嘗試重新框選，或更換識別框內的場景／視角與天氣。",
        "roi_reselect_tip": "建議重新框選或變更選區內畫面，把浮標上方的倒計時條和可能出現 !! 的區域完整框進去。",
        "log_input_mode_osc": "🎛️ 已切換為「OSC」：送出 /input/UseRight。",
        "log_input_mode_mouse": "🖱️ 已切換為「模擬左鍵」：直接送出滑鼠點擊。",
        "source": "擷取來源",
        "source_printwindow": "✨ PrintWindow",
        "source_screen": "🖥️ 螢幕",
        "source_hint": "PrintWindow 無視遮擋，螢幕被蓋住就抓不到",
        "roi_status": "識別區域：（未設定）",
        "roi_auto": "識別區域：全屏自動（不需框選）",
        "roi_manual_set": "識別區域：手動框選（已設定）",
        "roi_manual_none": "識別區域：手動框選（尚未設定）",
        "monitor": "監控畫面",
        "no_screen": "（無畫面：請確認 VRChat 已開啟且未被其他程式完全遮擋）",
        "default_window_size": "⤴️ 預設窗口大小",
        "debug_window": "🪟 Debug 窗口",
        "restore_default_params": "🔄 恢復預設參數",
        "osc_test": "🎣 手動測試 OSC 左鍵",
        "osc_test_pressed": "🔻 已按住…放開即收杆",
        "params_restored": "參數已恢復為預設值。",
        "roi_custom": "識別區域：X={x}  Y={y}  W={w}  H={h}",
        "self_train": "自訓練（自動微調門檻）",
        "param_export": "📋 導出參數",
        "param_import": "📥 導入參數",
        "param_export_done": "📋 參數已複製到剪貼板（可直接貼給他人）。",
        "param_import_done": "📥 已從剪貼板導入參數。",
        "param_import_fail": "❌ 剪貼板內容不是有效的參數，未做任何變更。",
        "param_import_empty": "❌ 剪貼板是空的。",
        "train_export": "🧠 導出訓練結果",
        "train_export_ok": "🧠 已導出訓練結果：{path}（可直接回報給開發者改進）",
        "train_export_empty": "🧠 尚無訓練資料：請先開啟「自訓練」並實際釣幾次。",
        "train_import": "📥 導入訓練結果",
        "train_import_ok": "🧠 已導入訓練結果：命中 {hits} 筆、未命中 {misses} 筆，門檻調整為 {thr:.2f}",
        "train_import_fail": "❌ 剪貼板內容不是有效的訓練結果，未做任何變更。",
        "train_import_empty": "❌ 剪貼板是空的。請先複製他人提供的訓練結果 JSON。",
        "train_import_badver": "⚠️ 訓練結果來自 v{ver}，與目前 v{cur} 不同；已盡量導入，僅供參考。",
        "train_saved": "🧠 訓練結果已自動儲存（命中 {hits} 筆、未命中 {misses} 筆）。",
        "train_loaded": "🧠 已載入上次儲存的訓練結果（命中 {hits} 筆、未命中 {misses} 筆）。",
        "log_source_printwindow": "✨ 已切換為「PrintWindow」：任何程式蓋住 VRChat 都不影響識別。",
        "log_source_screen": "🖥️ 已切換為「螢幕擷取」：被其他視窗蓋住時可能抓不到。",
        "log_pw_blank": "ℹ️ 本遊戲的 PrintWindow 拿不到畫面（正常現象），已自動改用螢幕擷取；不影響使用。",
        "log_pw_unavailable": "ℹ️ 此環境不支援 PrintWindow，已自動改用螢幕擷取；不影響使用。",
        "log_pw_ok": "✅ PrintWindow 可用：其他程式蓋住 VRChat 也不影響識別。",
        "log_mode_auto": "🌐 已切換為「全屏自動」模式。",
        "log_mode_manual_set": "✂️ 已切換為「手動框選」：只在框選區域內識別。",
        "log_mode_manual_none": "✂️ 已切換為「手動框選」，請按「✂️ 框選識別區域」設定範圍。",
        "started": "▶ 自動化已啟動",
        "stopped": "⏹ 自動化已停止",
        "template_missing": "缺少模板",
        "template_msg": "請將 {tpl} 放在程式同目錄。",
        "no_vrchat": "請先啟動 VRChat 遊戲。",
        "roi_saved": "✅ 已儲存識別區域",
        "roi_cancel": "已取消框選。",
        "roi_fail": "❌ 框選失敗：無法取得 VRChat 畫面。",
        "no_roi_manual": "手動框選模式需要先設定識別範圍。\n請按「✂️ 框選識別區域」框出範圍，或改用「🌐 全屏自動」。",
        "capture_excluded_on": "✅ 已啟用視窗擷取排除：工具視窗可以和其他程式一起丟到後面，擷取到的仍是純遊戲畫面。",
        "capture_excluded_off": "⚠️ 本系統不支援視窗擷取排除，請勿讓工具視窗蓋住倒計時條。",
        "template_loaded": "✅ 已載入模板 {tpl} ({w}x{h}，{area} 前景像素)",
        "template_fail": "❌ {err}",
    },
    "en": {
        "app_title": APP_TITLE,
        "waiting": "Waiting for VRChat…",
        "log_title": "Log",
        "log_clear": "🗑️ Clear Log",
        "log_save": "💾 Save Log",
        "log_pause": "⏸️ Pause",
        "log_resume": "▶️ Resume",
        "dump_frame": "📸 Dump Frame (developer only)",
        "lang": "Language",
        "not_running": "Not running (F3)",
        "running": "Running (F3)",
        "params": "Parameters",
        "cast_hold": "Cast hold (s)",
        "click_hold": "Click hold (s)",
        "reel_wait": "Reel→Store (s)",
        "store_wait": "Store→Cast (s)",
        "retry_timeout": "Wait for bar (s)",
        "lost_grace": "Bar lost grace (s)",
        "max_retry": "Max retries",
        "confirm_frames": "Confirm frames",
        "match_threshold": "Match threshold",
        "search_timeout": "Search timeout (s)",
        "recast_delay": "Recast delay (s)",
        "desat_sens": "Desaturation sensitivity",
        "slant_tol": "Slant tolerance (x)",
        "quick": "Quick actions",
        "select_roi": "✂️ Select Region",
        "clear_roi": "🗑️ Clear Saved Region",
        "mode": "Recognition Mode",
        "mode_auto": "🌐 Auto",
        "mode_manual": "✂️ Manual",
        "mode_hint": "🌐 Auto: scan full screen for the timer bar | ✂️ Manual: selected region only",
        "mode_hint_auto": "🌐 Auto mode: scans the full screen — slower on high-resolution displays. Switch to Manual and shrink the region for speed.",
        "mode_hint_manual": "✂️ Manual mode: detects only inside the selected region. Smaller is smoother — cover the area where the timer bar can appear, but keep slack for view and bobber movement while keeping it as small as possible.",
        "input_mode": "Action Mode",
        "input_mode_osc": "🎛️ OSC (default)",
        "input_mode_mouse": "🖱️ Simulated left click",
        "input_mode_hint_auto": "OSC: sends /input/UseRight; requires OSC enabled in VRChat.",
        "input_mode_hint_mouse": "Simulated click: sends real mouse clicks, no OSC needed, but takes over the physical mouse.",
        "flow": "Detection flow",
        "flow_bar": "⏱️ Timer-bar flow (default)",
        "flow_glyph": "❗ !!-only flow",
        "flow_bar_desc": "Timer-bar flow: cast → wait for the bar → watch for !! above it → reel → store → recast. The bar is the main signal: steadier, but a bit slower.",
        "flow_glyph_desc": "!!-only flow: cast → start over from casting → reel the moment !! appears → store → recast. No bar needed, fastest reaction, but more sensitive to other warm-colored objects.",
        "flow_note": "Mutually exclusive; detecting !! always reels first, then returns to the current flow.",
        "params_hint": "⏱ Changes apply immediately (grayed names are unused by the current flow).",
        "identify_tip": "If detection keeps failing, reselect the region or change the scene/view and weather inside it.",
        "roi_reselect_tip": "Reselect the region or change the scene inside it, and fully include the timer bar above the bobber plus the area where !! can appear.",
        "log_input_mode_osc": "🎛️ Switched to \"OSC\": sending /input/UseRight.",
        "log_input_mode_mouse": "🖱️ Switched to \"Simulated click\": sending real mouse clicks.",
        "source": "Capture Source",
        "source_printwindow": "✨ PrintWindow",
        "source_screen": "🖥️ Screen",
        "source_hint": "PrintWindow ignores occlusion, screen is blocked by cover",
        "roi_status": "Region: (not set)",
        "roi_auto": "Region: Full-screen auto",
        "roi_manual_set": "Region: Manual (set)",
        "roi_manual_none": "Region: Manual (not set)",
        "started": "▶ Automation started",
        "stopped": "⏹ Automation stopped",
        "template_missing": "Missing template",
        "template_msg": "Please place {tpl} in the program directory.",
        "no_vrchat": "Please launch VRChat first.",
        "roi_saved": "✅ Region saved",
        "roi_cancel": "Region selection cancelled.",
        "roi_fail": "❌ Region selection failed: cannot get VRChat frame.",
        "no_roi_manual": "Manual mode requires a region first.\nPress “✂️ Select Region” or switch to “🌐 Auto”.",
        "capture_excluded_on": "✅ Window capture exclusion enabled: tool window is transparent to capture.",
        "capture_excluded_off": "⚠️ Capture exclusion not supported on this system.",
        "template_loaded": "✅ Template loaded {tpl} ({w}x{h}, {area} foreground px)",
        "template_fail": "❌ {err}",
        "log_source_printwindow": "✨ Switched to \"PrintWindow\": windows covering VRChat won't affect recognition.",
        "log_source_screen": "🖥️ Switched to \"Screen capture\": may fail if covered by another window.",
        "log_pw_blank": "ℹ️ PrintWindow returns a blank frame for this game (expected). Switched to screen capture automatically; no action needed.",
        "log_pw_unavailable": "ℹ️ PrintWindow is unavailable in this environment. Switched to screen capture automatically; no action needed.",
        "log_pw_ok": "✅ PrintWindow is available: other windows covering VRChat won't affect recognition.",
        "log_mode_auto": "🌐 Switched to \"Auto\" mode.",
        "log_mode_manual_set": "✂️ Switched to \"Manual\" mode: only inside selected region.",
        "log_mode_manual_none": "✂️ Switched to \"Manual\" mode. Press \"✂️ Select Region\" to set range.",
        "monitor": "Monitor",
        "no_screen": "(No screen: make sure VRChat is open and not fully covered by another window)",
        "default_window_size": "⤴️ Default Window Size",
        "debug_window": "🪟 Debug Window",
        "restore_default_params": "🔄 Restore Default Parameters",
        "osc_test": "🎣 手動測試 OSC 左鍵",
        "osc_test_pressed": "🔻 已按住…放開即收杆",
        "params_restored": "Parameters restored to defaults.",
        "roi_custom": "Region: X={x}  Y={y}  W={w}  H={h}",
        "self_train": "Self-training (auto-tune threshold)",
        "param_export": "📋 Export params",
        "param_import": "📥 Import params",
        "param_export_done": "📋 Parameters copied to clipboard.",
        "param_import_done": "📥 Parameters imported from clipboard.",
        "param_import_fail": "❌ Clipboard does not contain valid parameters; nothing changed.",
        "param_import_empty": "❌ Clipboard is empty.",
        "train_export": "🧠 Export training data",
        "train_export_ok": "🧠 Training data exported: {path}",
        "train_export_empty": "🧠 No training data yet — enable self-training and fish a few rounds first.",
        "train_import": "📥 Import training data",
        "train_import_ok": "🧠 Training data imported: {hits} hits, {misses} misses; threshold set to {thr:.2f}",
        "train_import_fail": "❌ Clipboard does not contain valid training data; nothing changed.",
        "train_import_empty": "❌ Clipboard is empty. Copy a training-data JSON from someone first.",
        "train_import_badver": "⚠️ Training data came from v{ver}, current is v{cur}; imported as best as possible — treat as reference only.",
        "train_saved": "🧠 Training data auto-saved ({hits} hits, {misses} misses).",
        "train_loaded": "🧠 Loaded saved training data ({hits} hits, {misses} misses).",
    },
    "ja": {
        "app_title": APP_TITLE,
        "waiting": "VRChat の画面を待機中…",
        "log_title": "実行ログ",
        "log_clear": "🗑️ ログ消去",
        "log_save": "💾 ログ保存",
        "log_pause": "⏸️ 一時停止",
        "log_resume": "▶️ 再開",
        "dump_frame": "📸 画像保存（開発者専用）",
        "lang": "言語",
        "not_running": "未起動 (F3 切替)",
        "running": "起動済み (F3 切替)",
        "params": "パラメータ設定",
        "cast_hold": "投竿蓄力(秒)",
        "click_hold": "クリック保持(秒)",
        "reel_wait": "リール→保管(秒)",
        "store_wait": "保管→再投(秒)",
        "retry_timeout": "バー出現待機(秒)",
        "lost_grace": "バー消失判定(秒)",
        "max_retry": "最大再試行回数",
        "confirm_frames": "確認フレーム数",
        "match_threshold": "一致閾値",
        "search_timeout": "検索タイムアウト(秒)",
        "recast_delay": "再投竿前待機(秒)",
        "desat_sens": "脱飽和の感度",
        "slant_tol": "傾き許容(倍)",
        "quick": "クイック操作",
        "select_roi": "✂️ 領域選択",
        "clear_roi": "🗑️ クリア保存済み領域",
        "mode": "認識モード",
        "mode_auto": "🌐 自動",
        "mode_manual": "✂️ 手動",
        "mode_hint": "🌐 自動：全画面でタイマーバーを検索 | ✂️ 手動：選択範囲のみ",
        "mode_hint_auto": "🌐 自動モード：全画面を検索します。解像度が高いほど重くなるため、✂️手動で範囲を狭めるのがおすすめです。",
        "mode_hint_manual": "✂️ 手動モード：選択範囲のみ検出します。狭いほど滑らか——タイマーバーが出うる領域を覆い、視点と浮標の移動分の余裕は残しつつ、できるだけ小さくしてください。",
        "input_mode": "操作モード",
        "input_mode_osc": "🎛️ OSC（既定）",
        "input_mode_mouse": "🖱️ 左クリック送信",
        "input_mode_hint_auto": "OSC：/input/UseRight を送信します。VRChat 側で OSC を有効にしてください。",
        "input_mode_hint_mouse": "左クリック送信：実際のマウスクリックを送ります。OSC 不要ですが、マウスを占有します。",
        "flow": "検出フロー",
        "flow_bar": "⏱️ タイマーバーフロー（既定）",
        "flow_glyph": "❗ !!のみフロー",
        "flow_bar_desc": "タイマーバーフロー：投げる → バー出現を待つ → バー上の !! を監視 → リール → 収納 → 再投。バーが主信号なので安定しますが少し遅めです。",
        "flow_glyph_desc": "!!のみフロー：投げる → !! が出た瞬間にリール → 収納 → 再投。バー不要で最速ですが、画面上の他の暖色物体に反応しやすいです。",
        "flow_note": "二者排他。!! を検出したら常にリールを優先し、その後は現在のフローに戻ります。",
        "params_hint": "⏱ 変更は即時反映（灰色の名前は現在のフローでは未使用）。",
        "identify_tip": "認識できない場合は、範囲を選び直すか、範囲内の場景・視点・天候を変えてみてください。",
        "roi_reselect_tip": "範囲を選び直すか範囲内の画面を変えて、浮標上のタイマーバーと !! が出うる領域を完全に含めてください。",
        "log_input_mode_osc": "🎛️「OSC」に切り替えました：/input/UseRight を送信します。",
        "log_input_mode_mouse": "🖱️「左クリック送信」に切り替えました：実際のクリックを送ります。",
        "source": "取得ソース",
        "source_printwindow": "✨ PrintWindow",
        "source_screen": "🖥️ 画面",
        "source_hint": "PrintWindow は遮蔽を無視、画面は遮蔽されると取得不可",
        "roi_status": "認識領域：（未設定）",
        "roi_auto": "認識領域：全画面自動（枠選択不要）",
        "roi_manual_set": "認識領域：手動枠選択（設定済）",
        "roi_manual_none": "認識領域：手動枠選択（未設定）",
        "monitor": "モニター画面",
        "no_screen": "（画面なし：VRChat が起動中で、他のウィンドウに完全に覆われていないことを確認してください）",
        "started": "▶ 自動化を開始",
        "stopped": "⏹ 自動化を停止",
        "template_missing": "テンプレート不足",
        "template_msg": "{tpl} をプログラムと同じフォルダに配置してください。",
        "no_vrchat": "まず VRChat を起動してください。",
        "roi_saved": "✅ 認識領域を保存",
        "roi_cancel": "領域選択をキャンセルしました。",
        "roi_fail": "❌ 領域選択に失敗：VRChat の画面を取得できません。",
        "no_roi_manual": "手動モードには領域が必要です。\n「✂️ 領域選択」で範囲を指定するか、「🌐 自動」に変更してください。",
        "capture_excluded_on": "✅ ウィンドウ取得除外を有効化：ツールウィンドウを他のアプリと重ねていても、取得結果は純粋なゲーム画面になります。",
        "capture_excluded_off": "⚠️ このシステムでは取得除外がサポートされていません。ツールウィンドウを倒計時バーの上に置かないでください。",
        "template_loaded": "✅ テンプレートを読み込みました {tpl} ({w}x{h}、前景ピクセル {area})",
        "template_fail": "❌ {err}",
        "log_source_printwindow": "✨「PrintWindow」に切り替えました：VRChat を覆っていても認識に影響しません。",
        "log_source_screen": "🖥️「画面キャプチャ」に切り替えました：別ウィンドウで隠れると取得できない場合があります。",
        "log_pw_blank": "ℹ️ このゲームでは PrintWindow が空の画像を返します（正常な動作）。自動で画面キャプチャに切り替えました。操作は不要です。",
        "log_pw_unavailable": "ℹ️ この環境では PrintWindow を利用できません。自動で画面キャプチャに切り替えました。操作は不要です。",
        "log_pw_ok": "✅ PrintWindow が利用可能です：VRChat を他のウィンドウが覆っていても認識に影響しません。",
        "log_mode_auto": "🌐「自動」モードに切り替えました。",
        "log_mode_manual_set": "✂️「手動」モードに切り替えました：選択範囲内のみ識別します。",
        "log_mode_manual_none": "✂️「手動」モードに切り替えました：「✂️ 領域を選択」で範囲を設定してください。",
        "default_window_size": "⤴️ デフォルトウィンドウサイズ",
        "debug_window": "🪟 Debug ウィンドウ",
        "restore_default_params": "🔄 デフォルトパラメータに戻す",
        "self_train": "自己学習（しきい値を自動調整）",
        "param_export": "📋 パラメータ書き出し",
        "param_import": "📥 パラメータ読み込み",
        "param_export_done": "📋 パラメータをクリップボードにコピーしました。",
        "param_import_done": "📥 クリップボードからパラメータを読み込みました。",
        "param_import_fail": "❌ クリップボードの内容は有効なパラメータではありません。変更していません。",
        "param_import_empty": "❌ クリップボードが空です。",
        "train_export": "🧠 学習結果を書き出す",
        "train_export_ok": "🧠 学習結果を書き出しました：{path}",
        "train_export_empty": "🧠 学習データがありません。まず「自己学習」を有効にして数回釣ってください。",
        "train_import": "📥 学習結果を読み込む",
        "train_import_ok": "🧠 学習結果を読み込みました：ヒット {hits} 件、ミス {misses} 件、しきい値を {thr:.2f} に設定",
        "train_import_fail": "❌ クリップボードの内容は有効な学習結果ではありません。変更していません。",
        "train_import_empty": "❌ クリップボードが空です。他者の学習結果 JSON をコピーしてください。",
        "train_import_badver": "⚠️ 学習結果は v{ver} 由来で、現在は v{cur} です。可能な範囲で読み込みましたが参考値として扱ってください。",
        "train_saved": "🧠 学習結果を自動保存しました（ヒット {hits} 件、ミス {misses} 件）。",
        "train_loaded": "🧠 保存済みの学習結果を読み込みました（ヒット {hits} 件、ミス {misses} 件）。",
        "osc_test": "🎣 手動測試 OSC 左鍵",
        "osc_test_pressed": "🔻 已按住…放開即收杆",
        "params_restored": "パラメータをデフォルトに戻しました。",
        "roi_custom": "認識領域：X={x}  Y={y}  W={w}  H={h}",
    },
}
# 語言選單顯示名稱（OptionMenu 顯示這裡的字，實際值仍是語言代碼）
LANG_NAMES = {
    "zh_cn": "简体中文",
    "zh_tw": "繁體中文",
    "en": "English",
    "ja": "日本語",
}
LANG_BY_NAME = {v: k for k, v in LANG_NAMES.items()}

CONFIG_NAME = "config.json"
TEMPLATE_NAME = "exclamation.png"
VRCHAT_PROC = "vrchat.exe"
OSC_ADDR = "/input/UseRight"

# 參數規格：(鍵, 標籤, 預設, 型別)
PARAM_SPECS = [
    ("cast_hold",       "拋竿蓄力(秒)", "0.5",  float),
    ("click_hold",      "點擊按住(秒)", "0.05", float),
    ("reel_wait",       "收杆→入庫(秒)", "1.0",  float),
    ("store_wait",      "入庫→再拋(秒)", "0.5",  float),
    ("retry_timeout",   "等條出現(秒)",  "30.0", float),
    ("lost_grace",      "條消失判定(秒)", "2.0",  float),
    ("max_retry",       "最大重試次數",  "5",    int),
    ("confirm_frames",  "確認幀數",      "2",    int),
    ("match_threshold", "匹配門檻",      "0.45", float),
    ("search_timeout",  "搜索超時停用(秒)", "60.0", float),
    ("recast_delay",    "重拋前等待(秒)", "0.5",  float),
    ("desat_sens",      "去飽和靈敏度",   "0.72", float),
    ("slant_tol",       "傾斜容差(倍)",   "1.5",  float),
]

DEFAULT_PARAMS = {k: (t(d)) for k, _, d, t in PARAM_SPECS}

# 顏色常數（BGR 與 HSV）
BLUE_HUE_RANGE = (82, 128)


# ======================================================================
#  參數容器（執行緒安全快照）
# ======================================================================
class Settings:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self.params = dict(DEFAULT_PARAMS)
        self.roi = None
        self.roi_frame = None          # (w, h) 截取當時的畫面尺寸
        # 識別區域模式："auto" = 全屏自動（預設）、"manual" = 手動框選。兩者互斥。
        self.mode = "auto"
        # 擷取來源：
        #   "screen"      = 螢幕擷取（mss/DXGI）—— **預設**
        #   "printwindow" = 直接截取 VRChat 視窗客戶區（無視任何視窗遮擋）
        # 預設用 screen 是因為 D-008 實測：VRChat（Unity/D3D11）的 PrintWindow
        # 一律回傳空白，設成預設只會每次啟動白探測一次並印一行讓人誤會的訊息。
        # 使用者若環境支援（實測可用）仍可在 UI 手動切到 PrintWindow。
        self.capture_source = "screen"
        # 自訓練（自適應門檻）：可選，預設關閉
        self.self_train = False
        # 操作模式："osc" = 送 OSC /input/UseRight（預設）、"mouse" = 直接模擬左鍵
        self.input_mode = "osc"
        # 偵測流程："bar" = 倒計時條流程（預設）、"glyph" = 只等 !! 的即時流程
        self.detect_flow = "bar"
        # 訓練結果（自訓練樣本 + 學習門檻）：持久化到 config.json，可匯出/匯入
        self.train_data = None

    # ---------------------------------------------------------- 存取
    def snapshot(self):
        with self._lock:
            return dict(self.params)

    def get(self, key):
        with self._lock:
            return self.params.get(key, DEFAULT_PARAMS.get(key))

    def set(self, key, value):
        with self._lock:
            self.params[key] = value

    def set_roi(self, roi, frame_size):
        with self._lock:
            self.roi = roi
            self.roi_frame = frame_size

    def clear_roi(self):
        with self._lock:
            self.roi = None
            self.roi_frame = None

    def get_roi(self):
        with self._lock:
            return self.roi, self.roi_frame

    # ---------------------------------------------------------- 識別模式
    def set_mode(self, mode):
        with self._lock:
            self.mode = "manual" if mode == "manual" else "auto"

    def get_mode(self):
        with self._lock:
            return self.mode

    # ---------------------------------------------------------- 擷取來源
    def set_capture_source(self, src):
        with self._lock:
            self.capture_source = (src if src in ("printwindow", "screen")
                                   else "screen")

    def get_capture_source(self):
        with self._lock:
            return self.capture_source, None

    # ---------------------------------------------------------- 自訓練
    def set_self_train(self, on):
        with self._lock:
            self.self_train = bool(on)

    def get_self_train(self):
        with self._lock:
            return bool(self.self_train)

    # ---------------------------------------------------------- 操作模式
    def set_input_mode(self, mode):
        with self._lock:
            self.input_mode = "mouse" if mode == "mouse" else "osc"

    def get_input_mode(self):
        with self._lock:
            return self.input_mode

    # ---------------------------------------------------------- 偵測流程
    def set_detect_flow(self, flow):
        with self._lock:
            self.detect_flow = "glyph" if flow == "glyph" else "bar"

    def get_detect_flow(self):
        with self._lock:
            return self.detect_flow

    # ---------------------------------------------------------- 訓練結果
    def set_train_data(self, data):
        with self._lock:
            if isinstance(data, dict):
                self.train_data = {
                    "hits": [float(v) for v in (data.get("hits") or [])][-40:],
                    "misses": [float(v) for v in (data.get("misses") or [])][-120:],
                    "threshold": data.get("threshold"),
                    "version": data.get("version") or VERSION,
                }
            else:
                self.train_data = None

    def get_train_data(self):
        with self._lock:
            return dict(self.train_data) if self.train_data else None

    # ---------------------------------------------------------- 檔案
    def load(self):
        if not os.path.exists(self.path):
            return False
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            with self._lock:
                for k, v in (data.get("params") or {}).items():
                    if k in DEFAULT_PARAMS:
                        try:
                            self.params[k] = type(DEFAULT_PARAMS[k])(v)
                        except (TypeError, ValueError):
                            pass
                roi = data.get("roi")
                if isinstance(roi, (list, tuple)) and len(roi) == 4:
                    self.roi = [int(v) for v in roi]
                    fr = data.get("roi_frame")
                    if isinstance(fr, (list, tuple)) and len(fr) == 2:
                        self.roi_frame = (int(fr[0]), int(fr[1]))
                self.mode = ("manual" if data.get("mode") == "manual"
                             else "auto")
                src = data.get("capture_source")
                self.capture_source = (src if src in ("printwindow", "screen")
                                       else "screen")
                self.self_train = bool(data.get("self_train", False))
                im = data.get("input_mode")
                self.input_mode = "mouse" if im == "mouse" else "osc"
                df = data.get("detect_flow")
                self.detect_flow = "glyph" if df == "glyph" else "bar"
                td = data.get("train_data")
                if isinstance(td, dict):
                    self.train_data = {
                        "hits": [float(v) for v in (td.get("hits") or [])][-40:],
                        "misses": [float(v) for v in (td.get("misses") or [])][-120:],
                        "threshold": td.get("threshold"),
                        "version": td.get("version") or VERSION,
                    }
            return True
        except (OSError, ValueError):
            return False

    def save(self):
        with self._lock:
            data = {
                "params": dict(self.params),
                "roi": list(self.roi) if self.roi else None,
                "roi_frame": list(self.roi_frame) if self.roi_frame else None,
                "mode": self.mode,
                "capture_source": self.capture_source,
                "self_train": self.self_train,
                "input_mode": self.input_mode,
                "detect_flow": self.detect_flow,
                "train_data": self.train_data,
            }
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False


# ======================================================================
#  視覺偵測核心（不依賴 Tk，可單獨測試）
# ======================================================================
class Detection:
    __slots__ = ("bar", "score", "glyph_box", "blue_mask", "warm_mask",
                 "glyph_global")

    def __init__(self, bar=None, score=0.0, glyph_box=None,
                 blue_mask=None, warm_mask=None, glyph_global=False):
        self.bar = bar
        self.score = score
        self.glyph_box = glyph_box
        self.blue_mask = blue_mask
        self.warm_mask = warm_mask
        # True = 該 !! 由「不依賴倒計時條」的全域備援路徑找到，
        # 誤判風險較高，狀態機需要更嚴格的連續確認。
        self.glyph_global = glyph_global

    def __bool__(self):
        return self.bar is not None


STICKY_SCALE_CONFIDENCE = 0.80

# 粗搜（半解析度）三段式判定的上下界。實測分佈：
#   有 !! 最低 0.729 ／ 無 !! 最高 0.202
# 高於 COARSE_ACCEPT 直接認定命中、低於 COARSE_REJECT 直接否決，
# 只有落在這兩者之間（極少數）才升級到全解析度細修。
# 目的：把「等待上鉤」時常態的無目標幀從 ~40ms 降到 ~6ms。
COARSE_ACCEPT = 0.45
COARSE_REJECT = 0.35


class Detector:
    """色偏穩健的倒計時條 + 驚嘆號偵測器。"""

    def __init__(self, template_path, match_threshold=0.45):
        self.template_path = template_path
        self.match_threshold = match_threshold
        self.tpl_mask = None
        self.tpl_area = 0
        self.error = None
        self._tpl_cache = {}
        # ---- 自適應學習（使用者要求「工具自行改善識別率」）----
        # 分別記錄「確定命中」與「確定未命中」的分數，
        # 自動把門檻推向兩群之間的中點，適應當下的天氣／濾鏡。
        # 使用者要求：此功能為「可選項」，預設關閉。
        self._hit_scores = []
        self._miss_scores = []
        self._adaptive_on = False
        self._learned_threshold = float(match_threshold)
        # ---- 倒計時條位置記憶（抗干擾漂移）----
        self._last_bar = None
        self._last_bar_t = 0.0
        # 全域 !! 路徑的門檻覆寫（None = 用 _global_threshold()）。
        # 「只等 !!」流程會設成使用者門檻，讓條不在時也收得到訊號。
        self.glyph_floor = None
        self.load_template()

    # ------------------------------------------------------ 自適應學習
    def learn_hit(self, score):
        """收到一次「確定命中」（狀態機判定上鉤）時記錄分數。"""
        self._hit_scores.append(float(score))
        if len(self._hit_scores) > 40:
            self._hit_scores.pop(0)
        self._update_threshold()

    def learn_miss(self, score):
        """收到一次「確定未命中」（條在、但沒上鉤）時記錄分數。"""
        self._miss_scores.append(float(score))
        if len(self._miss_scores) > 120:
            self._miss_scores.pop(0)
        self._update_threshold()

    def _update_threshold(self):
        """把門檻推向「命中群」與「未命中群」之間，自動適應當下環境。

        只有兩群都累積足夠樣本、且確實分得開時才調整，
        避免樣本太少就把門檻帶歪。
        """
        if not self._adaptive_on:
            return
        if len(self._hit_scores) < 3 or len(self._miss_scores) < 10:
            return
        hit_lo = float(np.percentile(self._hit_scores, 10))
        miss_hi = float(np.percentile(self._miss_scores, 90))
        # 兩群必須有明顯間隙，否則維持原門檻（環境太亂，別亂調）
        if hit_lo <= miss_hi + 0.05:
            return
        mid = (hit_lo + miss_hi) / 2.0
        # 限制在合理範圍，避免極端值把門檻推到不可用
        self._learned_threshold = max(0.25, min(0.80, mid))

    @property
    def effective_threshold(self):
        return self._learned_threshold

    # ------------------------------------------------------ 訓練結果持久化
    def export_samples(self):
        """把學習樣本與學習門檻匯出成可存檔／分發的 dict。"""
        return {
            "hits": list(self._hit_scores),
            "misses": list(self._miss_scores),
            "threshold": round(float(self._learned_threshold), 4),
            "version": VERSION,
        }

    def import_samples(self, data):
        """從他人（或自己上次）的訓練結果還原樣本與門檻。

        回傳 (hits, misses) 樣本數；資料不合法時丟 ValueError。
        """
        if not isinstance(data, dict):
            raise ValueError("not a dict")
        try:
            hits = [float(v) for v in (data.get("hits") or [])][-40:]
            misses = [float(v) for v in (data.get("misses") or [])][-120:]
        except (TypeError, ValueError):
            raise ValueError("bad sample values")
        if not hits and not misses:
            raise ValueError("empty samples")
        self._hit_scores = hits
        self._miss_scores = misses
        thr = data.get("threshold")
        if thr is not None:
            try:
                self._learned_threshold = max(0.25, min(0.80, float(thr)))
            except (TypeError, ValueError):
                pass
        self._update_threshold()
        return len(hits), len(misses)

    # ------------------------------------------------------ 模板
    def load_template(self):
        img = cv2.imread(self.template_path, cv2.IMREAD_UNCHANGED)
        if img is None:
            self.error = f"找不到模板檔：{self.template_path}"
            return False
        if img.ndim == 3 and img.shape[2] == 4:
            bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        elif img.ndim == 3:
            bgr = img
        else:
            bgr = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)

        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
        hh, ss, vv = cv2.split(hsv)
        mask = ((hh >= 12) & (hh <= 45) & (ss >= 80) & (vv >= 100)).astype(np.uint8)
        if int(mask.sum()) < 40:                      # 使用者換圖時的後備方案
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            _, mask = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            if int(mask.sum()) > mask.size * 0.5:      # Otsu 抓到背景 → 取反
                mask = 1 - mask
        ys, xs = np.nonzero(mask)
        if len(xs) < 20:
            self.error = "模板圖中找不到可辨識的前景像素。"
            return False
        x0, x1, y0, y1 = xs.min(), xs.max(), ys.min(), ys.max()
        self.tpl_mask = (mask[y0:y1 + 1, x0:x1 + 1] * 255).astype(np.uint8)
        self.tpl_area = int((self.tpl_mask > 0).sum())
        # 灰度結構模板：供「色偏免疫」路徑使用。
        # 配合 TM_CCOEFF_NORMED 只比結構不比顏色。
        self.tpl_gray = (self.tpl_mask > 0).astype(np.uint8) * 255
        self._tpl_cache = {}
        self._last_scale = None
        self.error = None
        return True

    # ------------------------------------------------------ 倒計時條（雙色）
    # 原始（裁切前）畫面尺寸。手動框選時 frame 會先被裁成 ROI，
    # 若用裁切後尺寸換算幾何門檻，使用者框小範圍反而讓 h_max 變小，
    # 同一個條會從「剛好可過」變成「必定失敗」（實測 ROI 309x747 時
    # hs=0.692、h_max=13，而全幀 1920x1001 時 h_max=18）。
    # 條的實際像素高度只跟遊戲視窗大小有關，與使用者框多大無關，
    # 所以門檻必須永遠用原始畫面尺寸換算。
    _ref_frame_size = None

    @staticmethod
    def _timer_scale(fh, fw):
        """解析度自適應係數：所有幾何門檻都以此換算，1080p = 1.0。

        手動框選時 `fh/fw` 是裁切後的 ROI 尺寸，但條的像素大小取決於
        **原始遊戲畫面**，不是 ROI。因此若 `_ref_frame_size` 已設定，
        一律優先用它換算，避免「ROI 框得越小、門檻越嚴」的反直覺行為。
        """
        ref = Detector._ref_frame_size
        if ref and ref[0] > 0 and ref[1] > 0:
            fh, fw = ref[0], ref[1]
        hs_h = fh / 1080.0 if fh > 0 else 1.0
        hs_w = fw / 1920.0 if fw > 0 else 1.0
        hs = max(hs_h, hs_w * 0.85)
        return max(0.45, min(3.0, hs))

    @staticmethod
    def _frame_ratio_refs(frame, fh, fw):
        """整幀的 R/G、B/G 中位數（免疫整體色偏的參考基準）。

        只需要代表值，抽 ~2 萬點即可，誤差 <1%，成本可忽略。
        """
        n_px = max(1, fh * fw)
        step = max(1, n_px // 20000)
        b = frame[:, :, 0].ravel()[::step].astype(np.float32) + 1.0
        g = frame[:, :, 1].ravel()[::step].astype(np.float32) + 1.0
        r = frame[:, :, 2].ravel()[::step].astype(np.float32) + 1.0
        rg_ref = float(np.median(r / g))
        bg_ref = float(np.median(b / g))
        if rg_ref <= 0.02:
            rg_ref = 0.30          # 幾乎無色的畫面，退回保守值
        if bg_ref <= 0.02:
            bg_ref = 1.40
        return rg_ref, bg_ref

    @staticmethod
    def _find_timer(frame):
        """找浮標上方的倒計時長條（時間流逝時右側會由亮轉暗）。

        實測三組真值樣本（使用者提供，含「水色與條色極近」的難例）：
          條   約 115~120 x 11~13，寬高比 9~11
          條    R/G = 0.029~0.037   B/G = 0.91~1.00   S >= 180
          水面  R/G = 0.148~0.293   B/G = 0.97~1.71   S = 179~225

        抗濾鏡的核心是「兩個通道比值同時成立」，完全不用絕對色相：
          1) R/G < 0.10  —— 條的紅色分量幾乎為零；水面最少的樣本也有 0.148
          2) B/G < 1.08  —— 條的藍不超過綠；正常水面 1.69~1.71
        單靠 B/G 無法處理「水色接近條色」的樣本（水 0.967 vs 條 0.907，
        只差 6%），但那種水面的 R/G 是 0.279，會被第 1 條乾淨排除。
        反過來單靠 R/G 也處理不了所有天氣，所以兩條必須同時用。

        紅月／血月濾鏡會整體抬高 R，兩條比值同時放寬仍然成立
        （已用 R×1.0~2.5 疊加 G/B 壓低驗證）。

        ---- 效能（兩階段）----
        直接在 1920x1080 上算比值約需 80ms/幀，其中大半花在 207 萬像素的
        float 轉換與逐像素比較。但條只有 120x13 ≈ 1600 像素，等於 99.9%
        的算力都耗在與條無關的水面上。因此改成：
          1) 粗定位：把畫面縮到 1/4，用同一套比值邏輯先找出「細長暗條」
             候選（~9ms；縮圖把雜訊平均掉，反而更穩）
          2) 精算：對每個候選回到原解析度只取那一小塊 ROI，跑完整判據
             （邊界、亮度、暗段延伸、形狀）——判據與舊版完全相同。
        低解析度時自動退成 1/2 或原尺寸，避免把條縮到看不見。
        """
        fh, fw = frame.shape[:2]
        hs = Detector._timer_scale(fh, fw)

        # 幾何門檻（與舊版一致，全部依解析度換算）
        w_min = max(12, int(40 * hs))
        w_max = max(w_min + 8, int(200 * hs))
        h_min = max(3, int(7 * hs))
        h_max = max(h_min + 2, int(20 * hs))
        run_max = max(24, int(95 * hs))
        total_min = max(24, int(70 * hs))
        bar_min_h = max(3, int(20 * hs))

        # 參考比值只算一次，粗定位與精算共用，避免重複開銷
        rg_ref, bg_ref = Detector._frame_ratio_refs(frame, fh, fw)

        cands = Detector._coarse_timer_candidates(
            frame, fh, fw, rg_ref, bg_ref)
        structural = False
        desat = False
        if not cands:
            # 路徑二（D-024）：相對去飽和條。
            # 實測 frame_20261213_* 這批素材：條是「被去飽和的灰條」
            # （S≈90~105），躺在高飽和橙色水面（S≈200~225）上，
            # R/G≈1.80、B/G≈0.30 —— 與藍青判據完全相反，顏色路徑必失敗。
            cands = Detector._desat_timer_candidates(frame, fh, fw)
            desat = bool(cands)
        if not cands:
            # 顏色路徑完全失效（極光／同色水面濾鏡）→ 改用結構備援（D-019）。
            # 只有「一個顏色候選都沒有」才會走到這裡，因此不影響既有 7 種色偏。
            cands = Detector._structure_timer_candidates(
                frame, fh, fw, w_min, w_max, h_min, h_max)
            structural = True
            if not cands:
                return None

        best = None
        for cand in cands[:6]:          # 候選通常 1~2 個，上限避免病態畫面
            got = Detector._refine_timer_region(
                frame, cand, fh, fw, rg_ref, bg_ref,
                w_min, w_max, h_min, h_max,
                run_max, total_min, bar_min_h,
                structural=structural, desat=desat)
            if got is None:
                continue
            total = got[0]
            if best is None or total > best[0]:
                best = got

        if best is None:
            return None
        _, x, y, w, h, run = best
        # 回傳整條（亮段 + 暗段）
        return (x, y, w + run, h)

    def _find_timer_stable(self, frame):
        """在 _find_timer 之上加「時序連續性」約束。

        使用者反映：畫面上有其他干擾時，條的識別會跑到別的地方去。
        原因是 _find_timer 只挑「最寬的細長暗條」，一旦畫面上出現另一條
        更寬的暗色 UI（例如載入條、聊天框、字幕條），它就會贏過真正的條。

        修正策略（不動原本的顏色/幾何判據）：
          1) 保留每個候選，而不是只留最寬那一個。
          2) 若上一幀剛確認過條的位置，且間隔很短，優先選「離舊位置最近」
             的候選；只有當新候選明顯更寬（超出比例門檻）時才允許跳走。
          3) 位置用指數平滑，避免逐幀抖動。
          4) 條消失超過一段時間才清除記憶，避免永遠黏在舊位置。
        """
        now = time.time()
        got = self._find_timer(frame)
        prev = self._last_bar

        # 記憶過期就丟棄
        if prev is not None and now - self._last_bar_t > 2.0:
            prev = None
            self._last_bar = None

        if got is None:
            return None

        if prev is not None:
            px, py, pw, ph = prev
            gx, gy, gw, gh = got
            pcx = px + pw * 0.5
            pcy = py + ph * 0.5
            gcx = gx + gw * 0.5
            gcy = gy + gh * 0.5
            # 以條高為尺度的距離（避免解析度影響）
            dist = max(abs(gcx - pcx) / max(1.0, float(ph)),
                       abs(gcy - pcy) / max(1.0, float(ph)))
            # 距離很遠且新條沒有明顯更寬 → 視為干擾，維持舊位置附近的結果
            if dist > 8.0 and gw < pw * 1.25:
                # 舊位置若仍能自己找到條，就沿用它
                return prev

            # 平滑：小幅位移用加權平均，避免紅框抖動
            if dist <= 6.0:
                sx = int(round(px * 0.55 + gx * 0.45))
                sy = int(round(py * 0.55 + gy * 0.45))
                sw = int(round(pw * 0.55 + gw * 0.45))
                sh = int(round(ph * 0.55 + gh * 0.45))
                got = (sx, sy, max(8, sw), max(3, sh))

        self._last_bar = got
        self._last_bar_t = now
        return got

    @staticmethod
    def _coarse_timer_candidates(frame, fh, fw, rg_ref, bg_ref):
        """在縮小畫面上快速找「細長暗條」候選，回傳全解析度座標清單。"""
        shortest = min(fh, fw)
        if shortest >= 600:
            div = 4
        elif shortest >= 320:
            div = 2
        else:
            div = 1

        if div > 1:
            small = cv2.resize(frame, (max(1, fw // div), max(1, fh // div)),
                               interpolation=cv2.INTER_AREA)
        else:
            small = frame
        sh, sw = small.shape[:2]

        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        ss = hsv[:, :, 1]
        b = small[:, :, 0].astype(np.float32) + 1.0
        g = small[:, :, 1].astype(np.float32) + 1.0
        r = small[:, :, 2].astype(np.float32) + 1.0
        rg = r / g
        bg = b / g

        mask = ((rg < rg_ref * 0.55) & (bg < bg_ref * 0.97)
                & (ss >= 60)).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                np.ones((3, 3), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                np.ones((2, 2), np.uint8))
        try:
            cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return []

        out = []
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 6 or h < 2:
                continue
            if w / float(h) < 2.0:
                continue
            # 經驗條固定在畫面最底部（約 93% 高度），永遠存在，絕不能當訊號
            if fh > 200 and (y + h) * div > fh * 0.86:
                continue
            out.append((x * div, y * div, w * div, h * div))
        return out

    # ------------------------------------------------------ 路徑二：相對去飽和
    # 條一定是「比周圍場景更去飽和」的一塊細長區域。
    # 真正的遊戲畫面裡，水面／天空都是高飽和度的彩色，而倒計時條的亮段
    # 被刻意做成低飽和的灰白色。這一點在各種濾鏡下都會保持「相對關係」，
    # 即使絕對顏色（藍青 / 暖白 / 偏紫）完全不同。
    _desat_offset = 0
    _desat_water_v = 0.0
    # 使用者可調（PARAM_SPECS 的 desat_sens）：越小越寬鬆。
    # 0.72 是實測掃描值（_probe_sweep.py）：0.62 只命中 2/4 個真值幀，
    # 0.72 起 4/4 全中；再往上只會多收假候選、不會多命中。
    desat_sens = 0.72
    # 傾斜容差（PARAM_SPECS 的 slant_tol）：條可能有少許斜率，
    # 1.0 = 完全水平；數值越大容許的斜率越多。實作方式見
    # `_desat_timer_candidates` 的水平投影（用較寬的核做閉運算，
    # 等效於容許 ±slant_tol 像素的傾斜）。
    slant_tol = 1.5

    @staticmethod
    def _desat_timer_candidates(frame, fh, fw):
        """路徑二：找「比場景明顯更去飽和」的細長色塊，回傳全解析度座標。

        為什麼不直接用顏色（D-024）：
          frame_20261213_* 這批真實素材裡，條是 S≈90~105 的灰白塊，
          背景水面是 S≈200~225 的橙色。既有判據要求「R/G 極低、B/G < 1」
          （藍青條），對這種畫面永遠是 0 個候選，連結構備援都救不回來
          （水面整片高飽和、低梯度，結構路徑也找不到）。

        判據（全部是相對值，不用絕對色相）：
          1) S < 場景中位飽和度 × 0.62 —— 明顯比周圍「更灰」
          2) V >= 55 —— 排除純黑陰影
          3) 細長形狀 3 <= 寬高比 <= 32
          4) 「兩階」驗證：條的亮段與右側暗段，至少一個通道差得夠開
             （dV >= 10 或 dS >= 18 或 dH >= 6）。單色桌面／單色 UI 方塊
             沒有這種內部分階，會被這一條擋掉。

        ⚠️ 這是補充路徑，不是取代：顏色路徑一旦有候選就完全不會走到這裡。
        另外記下 `_desat_water_v`（場景整體亮度），供精算階段判斷
        「條的暗紅尾巴到哪裡結束」。
        """
        Detector._desat_offset = 0
        Detector._desat_water_v = 0.0
        if min(fh, fw) < 200:
            return []

        # ⚠️ 這裡刻意不用 1/4 縮圖（顏色路徑可以，這條不行）：
        # 條只有 12px 高，INTER_AREA 縮 4 倍後只剩 3px，飽和度對比被
        # 平均掉，遮罩只剩中間 1~2 行 → 形狀判據全滅（實測 3 幀全部 MISS）。
        # 縮 2 倍仍保有 6px，實測可穩定命中，成本也還能接受。
        shortest = min(fh, fw)
        div = 2 if shortest >= 320 else 1
        if div > 1:
            small = cv2.resize(frame, (max(1, fw // div), max(1, fh // div)),
                               interpolation=cv2.INTER_AREA)
        else:
            small = frame

        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        ss = hsv[:, :, 1]
        vv = hsv[:, :, 2]

        # 條由兩段組成：灰白亮段（S 明顯低於場景）+ 暗紅尾段。
        # 候選只用「相對去飽和」抓前半段（鑑別力最強），尾段交給
        # `_refine_timer_region` 的暗段延伸補回來。
        # 為什麼不加「更暗」條件：實測會把整片暗色岩石一起吞進來
        # （單一輪廓 1920x1000），候選直接爆掉。
        s_ref = float(np.median(ss.ravel()[::7]))
        v_ref = float(np.percentile(vv.ravel()[::7], 70))
        s_lim = max(38.0, s_ref * Detector.desat_sens)
        if s_ref < 70.0:
            # 整個畫面本來就低飽和（雪景／灰階濾鏡）→ 這條路徑沒有鑑別力，
            # 交給結構備援處理，避免回傳滿畫面的假候選。
            return []

        Detector._desat_water_v = v_ref

        # 以「條周圍的水面」為局部基準：整幀中位數會被大片暗色岩石／天空
        # 拉低，導致同一條在不同幀裡時有時無（實測 091059/091103 就是這樣）。
        # 做法：先粗篩一次，再對每個候選上方一小塊取飽和度中位數當局部參考。
        mask = ((ss < s_lim) & (vv >= 55)).astype(np.uint8) * 255
        # 傾斜容差：用「橫向閉運算」把同一列被斜切斷開的像素接起來。
        # 條有斜率時，遮罩在同一列會斷成幾段，輪廓被切碎、寬高比不足；
        # 閉運算核的寬度由 slant_tol 決定（1.5 → 9px，實測足以接回 ±3° 的斜條）。
        _kc = max(5, int(round(9 * Detector.slant_tol / 1.5)))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                np.ones((1, _kc), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                np.ones((2, 3), np.uint8))
        try:
            cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return []

        out = []
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 5 or h < 2:
                continue
            ar = w / float(h)
            if ar < 3.0 or ar > 32.0:
                continue
            # 經驗條固定在畫面最底部，永遠存在，不能當訊號
            if fh > 200 and (y + h) * div > fh * 0.86:
                continue
            if cv2.contourArea(cnt) / float(max(1, w * h)) < 0.45:
                continue
            # 兩階驗證：灰白亮段 + 右側暗段（或反之）
            sp = max(1, int(w * 0.4))
            lv = float(np.median(vv[y:y + h, x:max(x + 1, x + sp)]))
            rv = float(np.median(vv[y:y + h, max(x, x + w - sp):x + w]))
            ls = float(np.median(ss[y:y + h, x:max(x + 1, x + sp)]))
            rs = float(np.median(ss[y:y + h, max(x, x + w - sp):x + w]))
            lh = float(np.median(hsv[y:y + h, x:max(x + 1, x + sp), 0]))
            rh_ = float(np.median(hsv[y:y + h, max(x, x + w - sp):x + w, 0]))
            d_v = abs(lv - rv)
            d_s = abs(ls - rs)
            d_h = min(abs(lh - rh_), 180.0 - abs(lh - rh_))
            if not (d_v >= 10.0 or d_s >= 18.0 or d_h >= 6.0):
                continue
            out.append((w * h, (x * div, y * div, w * div, h * div)))

        if not out:
            return []
        out.sort(reverse=True)
        return [c[1] for c in out[:4]]

    @staticmethod
    def _structure_timer_candidates(frame, fh, fw, w_min, w_max, h_min, h_max):
        """結構備援：完全不看顏色，只靠「幾何結構」找倒計時條候選。

        為什麼需要（D-019，極光／特殊濾鏡）：
          使用者實測「極光天氣時，水面顏色與倒計時條非常接近，條認不到」。
          合理重現後量到：水面被推向條色到 R/G≈0.057、B/G≈1.000 時，
          條是 R/G≈0.035、B/G≈0.970 —— **兩者顏色已幾乎相同**。
          `_coarse_timer_candidates` 用的是相對比值
          （`rg < rg_ref*0.55`），當水面本身就是同色時，rg_ref 被水面拉低，
          條再也無法低於它的一半 → 粗定位回傳 0 個候選 → 後面全部不執行。

          這是「相對顏色判據」的物理極限，不是參數調不好。
          但同一張畫面上，條的**結構**仍然是獨特的（實測 t=1.00 時）：
            • 上下邊界梯度峰值 ≈312（水面只有波紋的低梯度）
            • 內部「亮段→暗段」垂直硬交界峰值 ≈252
            • 條內部是「亮段 + 暗段」兩個亮度階層：column-mean 極差實測
              63.0，相鄰水面只有 23.8（**不是**「亮度平坦」，舊註解寫錯）

        與 D-002 的關係（重要，不可誤解）：
          D-002 禁止的是「用亮度/灰度結構**單獨**判定條」當主判據，
          因為漸層的亮暗邊界會產生 0.43~0.47 的假分數衝破門檻 → 假收杆。
          這裡**不是**主判據：只有在顏色路徑**完全找不到任何候選**時才啟用，
          而且仍然要求「細長條形狀 + 上下硬邊同時存在 + 內部有亮暗交界」，
          不是單純的亮度漸層。顏色路徑正常時（7 種色偏自測）永遠不會走到這裡。

        ---- 效能（只改百分位的算法，判據完全不變）----
        舊版整段跑全解析度，兩個梯度百分位（99.2 / 99.0）各約 38ms，
        總中位 100.0ms（`_aurora_perf.py` 實測）——備援一旦啟動就明顯卡幀。
        瓶頸是對 207 萬個 float 做完整排序，其餘 Sobel / band / 輪廓都只有幾 ms。

        改法是「等距抽樣算百分位」（`_struct_pct.py` 實測，1920x1001）：
          exact percentile(gy,99.2) : 38.22 ms  →  值 22.00
          stride 8  抽樣            :  2.82 ms  →  值 22.00（相同）
          stride 16 / 32 抽樣       :  3.17 / 1.15 ms → 值 22.00（相同）
        三個場景（極光 t=1.00 / t=0.85 / 正常水面）全部一致 —— 梯度值本身
        是量化過的整數，99.2 百分位落在一個很常見的值上，抽樣不會改變它。

        為什麼**不**改成 1/4 縮圖（與 D-005 顏色路徑同構）：
        實測過，會失效。條只有 12px 高，INTER_AREA 縮到 div=4 後只剩 3px，
        梯度被平均掉，候選直接變成 0 個（`_struct_ab2.py` 實測）：
          舊版全解析度      → bar=(945, 759, 84, 12)
          div=4 INTER_AREA  → bar=None        ← 偵測失效
          div=4 INTER_LINEAR→ bar=(944, 756, 84, 12)  ← 近似但不等，且無收益
        顏色路徑能用縮圖是因為它只找「大面積色塊」，結構路徑要靠細邊，
        兩者的可縮性不同，不能照搬。
        """
        if min(fh, fw) < 200:
            return []

        g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        # 垂直梯度：抓「條的上下邊界」（水平長直邊）
        # 水平梯度：抓「亮段→暗段的硬交界」（垂直邊）
        # 用 CV_16S 而非 CV_32F：梯度值域遠小於 16 位元，`_struct_prof4.py`
        # 實測最大差異 0.0、band 逐位元相同，但記憶體頻寬減半，快約 3ms/條。
        gy = np.abs(cv2.Sobel(g, cv2.CV_16S, 0, 1, ksize=3))
        gx = np.abs(cv2.Sobel(g, cv2.CV_16S, 1, 0, ksize=3))

        # 自適應門檻：用整張畫面的梯度分佈當基準，避免絕對值受天氣影響。
        # 百分位只取代表值，等距抽樣即可：`_struct_pct.py` 實測 1920x1001 上
        # 精算 38.22ms vs 抽樣 2.82ms，三個場景（極光 x2 / 正常）值完全相同。
        # 這是本函式唯一的高成本步驟，其餘 Sobel / band / 輪廓只有幾 ms。
        gy_thr = max(40.0, float(np.percentile(gy.ravel()[::8], 99.2)))
        gx_thr = max(40.0, float(np.percentile(gx.ravel()[::8], 99.0)))

        # 先取「有強烈水平長邊」的列（條的上下緣），再往內找亮暗交界。
        # 合併核要夠寬：同色水面上，亮段的上下緣幾乎沒有梯度（條與水同色），
        # 只有暗段才有邊，所以邊會被切成好幾段，必須先合併再配對。
        # 用 cv2.compare 而非 numpy 布林運算：輸出完全相同，但省掉 uint8
        # 轉型與乘 255（`_struct_prof3.py` 實測 6.70ms → 1.47ms）。
        band = cv2.compare(gy, gy_thr, cv2.CMP_GE)
        band = cv2.morphologyEx(band, cv2.MORPH_CLOSE,
                                np.ones((1, max(5, w_min // 2)), np.uint8))
        band = cv2.dilate(band, np.ones((1, max(5, w_min // 2)), np.uint8))
        try:
            cnts = cv2.findContours(band, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return []

        rows = []
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < w_min:
                continue
            # 只收集「水平細長」的邊（高度很小）
            if h > max(3, int(h_max * 0.9)):
                continue
            rows.append((x, y, w, h))
        if not rows:
            return []

        # 兩條水平邊「上下配對」→ 中間就是條的候選區域
        rows.sort(key=lambda r: r[1])
        out = []
        for i in range(len(rows)):
            ax, ay, aw, _ah = rows[i]
            for j in range(i + 1, min(i + 6, len(rows))):
                bx, by, bw2, _bh2 = rows[j]
                th = by - ay
                if th < h_min or th > h_max:
                    continue
                # 左右要大致對齊（同一條的上下緣）
                ox1 = max(ax, bx)
                ox2 = min(ax + aw, bx + bw2)
                ow = ox2 - ox1
                if ow < w_min:
                    continue
                # 形狀必須是細長條
                if ow / float(th) < 5.0 or ow / float(th) > 30.0:
                    continue
                # 條不能貼在畫面最底部（那是經驗條，永遠存在）
                if fh > 200 and by > fh * 0.86:
                    continue
                # 必須有「亮段→暗段」的垂直硬交界，這排除純漸層與水面波紋
                seg_gx = gx[ay:by, ox1:ox2]
                if seg_gx.size == 0:
                    continue
                col_peak = float(np.percentile(seg_gx, 99.5))
                if col_peak < gx_thr:
                    continue
                # 條的特徵不是「平坦」，而是「兩個亮度階層」（亮段 + 暗段）。
                # 用 column-mean 的極差當判據：條會有極大的階差，
                # 水面波紋只是平緩起伏。
                seg_g = g[ay:by, ox1:ox2]
                if seg_g.shape[0] < 2 or seg_g.shape[1] < 2:
                    continue
                col_mean = seg_g.mean(axis=0)
                step = float(col_mean.max() - col_mean.min())
                above = g[max(0, ay - th):max(1, ay - 1), ox1:ox2]
                above_step = 0.0
                if above.shape[0] >= 2 and above.shape[1] >= 2:
                    acm = above.mean(axis=0)
                    above_step = float(acm.max() - acm.min())
                # 必須有明顯的亮暗階差，且明顯大於相鄰水面的起伏
                if step < 40.0:
                    continue
                if above_step > 0.0 and step < above_step * 1.8:
                    continue
                out.append((ox1, ay, ow, th))
                if len(out) >= 6:
                    return out
        return out

    @staticmethod
    def _refine_timer_region(frame, cand, fh, fw, rg_ref, bg_ref,
                             w_min, w_max, h_min, h_max,
                             run_max, total_min, bar_min_h,
                             structural=False, desat=False):
        """在原解析度的候選 ROI 上跑完整判據。回傳 (total, x, y, w, h, run)。

        structural=True（D-019 極光備援）：候選是由
        `_structure_timer_candidates` 用幾何結構找到的細長條。
        此時不用顏色遮罩重找輪廓（水面與條同色，必然找不到），
        直接把候選框合成為矩形輪廓，餵給下方**完全相同**的判據。

        desat=True（D-024 去飽和備援）：候選是由
        `_desat_timer_candidates` 找到的低飽和灰條。這裡改成
        「相對飽和度」遮罩重找輪廓，其餘判據完全相同。
        """
        cx, cy, cw, ch = cand
        # 右側要多留，因為「暗段延伸」是往右掃的
        pad_l = max(12, int(cw * 0.30))
        pad_r = max(24, int(run_max) + 12)
        pad_y = max(10, int(ch * 2.0))
        x1 = max(0, cx - pad_l)
        x2 = min(fw, cx + cw + pad_r)
        y1 = max(0, cy - pad_y)
        y2 = min(fh, cy + ch + pad_y)
        if x2 - x1 < 16 or y2 - y1 < 6:
            return None

        roi = frame[y1:y2, x1:x2]
        rh, rw = roi.shape[:2]

        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        ss = hsv[:, :, 1]
        vv = hsv[:, :, 2]

        b = roi[:, :, 0].astype(np.float32) + 1.0
        g = roi[:, :, 1].astype(np.float32) + 1.0
        r = roi[:, :, 2].astype(np.float32) + 1.0
        rg = r / g
        bg = b / g

        if structural:
            # 候選框 → 矩形輪廓（相對於 ROI），沿用同一套判據
            bx = max(0, cx - x1)
            by = max(0, cy - y1)
            bw_ = min(rw - bx, cw)
            bh_ = min(rh - by, ch)
            if bw_ < 2 or bh_ < 2:
                return None
            cnts = [np.array([[[bx, by]], [[bx + bw_ - 1, by]],
                              [[bx + bw_ - 1, by + bh_ - 1]],
                              [[bx, by + bh_ - 1]]], dtype=np.int32)]
        elif desat:
            # 相對判據遮罩：只看「比這塊 ROI 的場景更灰」的像素，
            # 完全不用絕對色相，因此暖色／冷色／紅月等濾鏡都能共用。
            s_loc = float(np.median(ss.ravel()[::3])) if ss.size else 0.0
            s_cut = max(38.0, s_loc * Detector.desat_sens)
            mask = ((ss < s_cut) & (vv >= 55)).astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                    np.ones((3, 9), np.uint8))
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                    np.ones((3, 3), np.uint8))
            try:
                cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                        cv2.CHAIN_APPROX_SIMPLE)[0]
            except Exception:
                return None
            # 遮罩失敗（例如候選框本身就很窄）→ 退回矩形輪廓，不要整條丟掉
            if not cnts:
                bx = max(0, cx - x1)
                by = max(0, cy - y1)
                bw_ = min(rw - bx, cw)
                bh_ = min(rh - by, ch)
                if bw_ >= 2 and bh_ >= 2:
                    cnts = [np.array([[[bx, by]], [[bx + bw_ - 1, by]],
                                      [[bx + bw_ - 1, by + bh_ - 1]],
                                      [[bx, by + bh_ - 1]]], dtype=np.int32)]
        else:
            mask = ((rg < rg_ref * 0.55) & (bg < bg_ref * 0.97)
                    & (ss >= 60)).astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                    np.ones((3, 9), np.uint8))
            mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                    np.ones((3, 3), np.uint8))
            try:
                cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                        cv2.CHAIN_APPROX_SIMPLE)[0]
            except Exception:
                return None

        best = None
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if not (w_min <= w <= w_max and h_min <= h <= h_max):
                continue
            if fh > 200 and (y + y1) + h > fh * 0.86:
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.55:
                continue

            cy0 = y + 2
            cy1 = max(y + 3, y + h - 2)
            lv = float(np.median(vv[cy0:cy1, x:x + w]))
            if lv < bar_min_h:
                continue

            # 亮度合理性：只排除「明顯比周圍亮很多」的區塊。
            # 某些濾鏡會讓條的 HSV-V 高於水面（V = max(R,G,B) 會被單通道
            # 拉滿），所以不能用「條必須較暗」當硬條件，否則會誤殺。
            #
            # ⚠️ 實測修正（debug_shots 真實案例 frame_20261211_210907.png）：
            # 這個世界的倒計時條是**亮青色**（亮段），不是暗條。
            # 條實測 lv=134、上下水面 ref_v=81 → lv/ref = 1.65，
            # 剛好超過原本的 1.30 硬門檻而被誤殺（真條 101x13 被丟掉，
            # 最後回傳 None）。同一張圖的假候選是 9x3、4x3 的雜訊碎片，
            # 寬高比只有 1.0~3.0，本來就會被「細長條」形狀判據排除。
            #
            # 因此放寬為：**形狀越像真正的細長條，就越允許它比周圍亮**。
            # 這不是放水，而是把「亮度」從獨立硬門檻降級為形狀的輔助：
            #   - 寬高比 < 6（不像條）→ 仍用嚴格 1.30，擋掉亮的雜塊
            #   - 寬高比 ≥ 6（確實是細長條）→ 放寬到 2.20
            # 實測真條 1.65 可通過，而寬高比不足的碎片仍被形狀條件擋掉。
            pad = max(4, int(h * 1.5))
            refs = []
            ay0, ay1 = max(0, y - pad), max(0, y - 1)
            by0, by1 = min(rh, y + h + 1), min(rh, y + h + pad)
            if ay1 > ay0:
                refs.append(float(np.median(vv[ay0:ay1, x:x + w])))
            if by1 > by0:
                refs.append(float(np.median(vv[by0:by1, x:x + w])))
            if refs:
                ref_v = min(refs)
                aspect = w / float(max(1, h))
                bright_cap = 2.20 if aspect >= 6.0 else 1.30
                if ref_v > 40 and lv > ref_v * bright_cap:
                    continue

            # 右側逐列延伸「暗段」：亮度掉到亮段的 62% 以下即算。
            # 用比例而非固定差值，這樣白天與夜晚的條都能成立。
            #
            # desat 模式另外放寬（D-024）：這類條的暗紅尾段只是「比水面暗」，
            # 並不比灰白亮段暗（實測亮段 V≈180、尾段 V≈200、水面 253）。
            # 若沿用 0.62 會在第一列就中斷，total 只剩 48、寬高比 4.8 被形狀
            # 判據擋掉。因此改用「水面亮度 ×0.90」當基準：尾段 200 < 222 通過，
            # 真正的水面 253 > 222 立刻停止，不會無限延伸。
            run_cap = lv * 0.62
            if desat and Detector._desat_water_v > 0:
                run_cap = max(run_cap, Detector._desat_water_v * 0.90)
            run = 0
            for cx2 in range(x + w, min(x + w + run_max, rw)):
                col_v = vv[cy0:cy1, cx2]
                if col_v.size == 0:
                    break
                mv = float(np.median(col_v))
                if mv > run_cap or mv < 20:
                    break
                run += 1

            # desat 模式的第二種延伸（D-024）：尾段不一定變暗。
            # 實測 091059/091103 的尾段是「高亮鮮紅」V≈249，跟水面一樣亮，
            # 暗段延伸得到 run=0，total 只剩 46、寬高比 4.6 → 被形狀判據否決。
            # 但尾段的**色相**穩定比周圍水面低 4~7（水面 H≈17，尾段 H≈7），
            # 這是純相對關係，不受濾鏡影響。因此在暗段失敗時改用色相延伸。
            if desat and run == 0:
                hh = hsv[:, :, 0]
                # 基準色相取「條的上方與下方水面」，不要取右側：
                # 候選框只框到灰白段，尾段就緊接在它右邊，取右側會把
                # 尾段自己當成基準（實測 h_ref=9，尾段 7，差值不足而中斷）。
                ref_rows = []
                rp = max(3, int(h * 1.2))
                ay0, ay1 = max(0, y - rp), max(0, y - 1)
                by0, by1 = min(rh, y + h + 1), min(rh, y + h + rp)
                if ay1 > ay0:
                    ref_rows.append(hh[ay0:ay1, :])
                if by1 > by0:
                    ref_rows.append(hh[by0:by1, :])
                if ref_rows:
                    h_ref = float(np.median(np.concatenate(
                        [r.ravel() for r in ref_rows])))
                    for cx2 in range(x + w, min(x + w + run_max, rw)):
                        col_h = hh[cy0:cy1, cx2]
                        if col_h.size == 0:
                            break
                        mh = float(np.median(col_h))
                        # 比周圍明顯偏紅（色相低於水面 4 以上）才算尾段
                        if not (mh < h_ref - 4.0):
                            break
                        run += 1

            total = w + run
            # 只約束「細長條」形狀（寬高比），不用絕對像素寬：
            # 解析度 / 視角 / 縮放都會改變絕對寬度，但條永遠是細長條。
            if total / float(h) < 6.0 or total / float(h) > 24.0:
                continue
            if total < total_min:
                continue
            if best is None or total > best[0]:
                best = (total, x + x1, y + y1, w, h, run)

        return best

    # ------------------------------------------------------ 主分析
    def analyze(self, frame, want_masks=False):
        if frame is None or frame.size == 0:
            return Detection()

        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        hh, ss, vv = cv2.split(hsv)

        fh, fw = frame.shape[:2]

        # 主要：雙色圓角長條（實機真正的倒計時條）
        # 用 _find_timer_stable：在原本判據之上加位置連續性，
        # 避免畫面出現其他暗色長條干擾時，識別跳到別的地方。
        bar = self._find_timer_stable(frame)

        # 藍色遮罩：色相帶放寬 + 相對紅通道的優勢。
        # 注意不能加「B >= G」條件：綠色霧氣會把藍條推成 H≈88 (G>B)，
        # 但藍／青的紅色分量永遠遠低於灰色段，用「B 明顯高於 R」才穩健。
        # 效能：全幀 blue mask 浪費 ~24ms。_find_bar / _find_bar_strict
        # 只需要條附近的區域，所以若 _find_timer 已定位到條，就只在那個
        # ROI 內算；找不到條時才退回全幀（條可能正要出現）。
        # b/r 只在真正用到的分支才轉 int16：全幀轉換一個通道約 5ms，
        # 原本 3 個通道全轉（含完全沒用到的 g）等於每幀白燒 5~10ms。
        if bar is not None:
            bx, by, bw, bh = bar
            pad = max(60, bw)
            mx1 = max(0, bx - pad)
            my1 = max(0, by - pad * 2)
            mx2 = min(fw, bx + bw + pad)
            my2 = min(fh, by + bh + pad * 2)
            blue_u8 = np.zeros((fh, fw), np.uint8)
            sub_h = hh[my1:my2, mx1:mx2]
            sub_s = ss[my1:my2, mx1:mx2]
            sub_v = vv[my1:my2, mx1:mx2]
            sub_b = frame[my1:my2, mx1:mx2, 0].astype(np.int16)
            sub_r = frame[my1:my2, mx1:mx2, 2].astype(np.int16)
            blue_sub = ((sub_h >= BLUE_HUE_RANGE[0]) & (sub_h <= BLUE_HUE_RANGE[1])
                        & (sub_s >= 55) & (sub_v >= 55) & (sub_b >= sub_r + 6))
            blue_u8[my1:my2, mx1:mx2] = (blue_sub.astype(np.uint8) * 255)
            blue_u8 = cv2.morphologyEx(blue_u8, cv2.MORPH_CLOSE,
                                       np.ones((3, 3), np.uint8))
            b = r = None
        else:
            b = frame[:, :, 0].astype(np.int16)
            r = frame[:, :, 2].astype(np.int16)
            blue = ((hh >= BLUE_HUE_RANGE[0]) & (hh <= BLUE_HUE_RANGE[1])
                    & (ss >= 55) & (vv >= 55) & (b >= r + 6))
            blue_u8 = (blue.astype(np.uint8) * 255)
            blue_u8 = cv2.morphologyEx(blue_u8, cv2.MORPH_CLOSE,
                                       np.ones((3, 3), np.uint8))
        # 註：曾加過「純亮度對比」備援，但實測在含暗色波紋的水面上
        # 有 1/8 會憑空認出條，導致狀態機誤以為在等魚而漏拋竿，故移除。
        # 倒計時條固定在浮標上方、不會貼在畫面最底部；
        # 貼底的那條是經驗條，永遠存在，絕不能當成訊號。
        if bar is None:
            cand = self._find_bar(blue_u8, hh, ss, vv, fw, fh)
            if cand is not None and cand[1] + cand[3] <= fh - 60:
                bar = cand
        if bar is None:
            # 備援：藍色水面和進度條同色時，寬鬆的遮罩會讓兩者連成一塊
            # 超大輪廓，導致上面那條路徑把真正的進度條吞掉。
            # 進度條本身飽和度與亮度都遠高於水面，用高門檻把它單獨切出來。
            # 效能：這條路徑每幀約 17ms。只有「藍遮罩幾乎鋪滿畫面」
            # 這種病態情況（水面與條同色）才可能有用；正常畫面先做
            # 一個廉價比例檢查直接跳過，省下大部分幀的開銷。
            blue_ratio = float(np.count_nonzero(blue_u8)) / float(fw * fh)
            if blue_ratio >= 0.35:
                cand = self._find_bar_strict(hh, ss, vv, b, r, fw, fh)
                if cand is not None and cand[1] + cand[3] <= fh - 60:
                    bar = cand
        score, box, warm = 0.0, None, None
        glyph_global = False
        if bar is not None:
            # 註：這裡只保留色相路徑。
            # 它用 delta = (blue_h - hh) % 180 的「相對色相」判定，
            # 本身就是整體色偏不變量；實測 7 種極端濾鏡全部 0.977，
            # 無驚嘆號時最高僅 0.52（餘量 0.456），不需要第二條路徑。
            # 曾經加過灰度結構路徑，但漸層條的亮暗邊界會產生
            # 0.43~0.47 的假分數，衝破 0.45 門檻而導致「提前收杆」，故移除。
            score, box, warm = self._find_glyph(hh, ss, vv, bar, fw, fh)
            # 使用者反映：驚嘆號還沒出現時，紅框就一直在無關的畫面上亂飄。
            # 原因是低分匹配仍然回傳了位置。這裡把「未達門檻」的框丟掉，
            # 只有真正確定命中才畫紅框；分數仍保留給狀態機判斷。
            if box is not None and score < self.match_threshold:
                box = None
        else:
            # ---------- 保險：全域驚嘆號 (!!) 備援 ----------
            # 倒計時條丟失或跑偏時，仍要能偵測到 !!，讓狀態機的
            # 全域攔截能立即切換到收杆流程（使用者明確要求的功能）。
            # 不依賴條作為色相基準，改用「模板形狀 + 暖色」雙重比對。
            score, box, warm = self._find_glyph_global(hh, ss, vv, fw, fh)
            # 全域路徑誤判風險較高：門檻再抬高一點，且必須是確定命中。
            # 「只等 !!」流程沒有條內比對可用，改用使用者門檻放寬，
            # 由狀態機的「連續 2 幀確認」負責抑制誤判。
            floor = (self.glyph_floor if self.glyph_floor is not None
                     else self._global_threshold())
            if box is not None and score < floor:
                box = None
            if box is not None:
                glyph_global = True

        if not want_masks:
            return Detection(bar, score, box, glyph_global=glyph_global)
        return Detection(bar, score, box, blue_u8, warm,
                         glyph_global=glyph_global)

    # ------------------------------------------------------ 倒計時條
    @staticmethod
    def _find_bar(blue_u8, hh, ss, vv, fw, fh):
        best = None
        best_w = 0
        contours = cv2.findContours(blue_u8, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if h < 5 or h > 40 or w < 20:
                continue
            if w / float(h) < 2.0:
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.72:
                continue

            bs = float(ss[y:y + h, x:x + w].mean())
            bv = float(vv[y:y + h, x:x + w].mean())
            if bv < 40:
                continue

            if not Detector._has_grey_partner(hh, ss, vv, x, y, w, h, bs, bv, fw):
                continue

            if w > best_w:
                best_w = w
                best = (x, y, w, h)
        return best

    @staticmethod
    def _find_bar_strict(hh, ss, vv, b, r, fw, fh):
        """備援：用高飽和／高亮度門檻單獨切出進度條。

        為什麼需要：藍色水面（H≈90 S≈150 V≈95）和倒計時條（H≈90 S≈227 V≈173）
        顏色太接近，寬鬆遮罩會讓兩者連成一塊覆蓋大半畫面的超大輪廓，
        於是 _find_bar 的 h<=40 與 fill>=0.72 會把真正的條一起排除。
        這裡改用遠高於水面的 S/V 門檻，水面自然被切掉。

        不影響原本的 7 種色偏自測：那條路徑若成功，根本不會走到這裡。
        """
        SAT_MIN, VAL_MIN, BR_MIN = 150, 120, 60
        mask = ((hh >= BLUE_HUE_RANGE[0]) & (hh <= BLUE_HUE_RANGE[1])
                & (ss >= SAT_MIN) & (vv >= VAL_MIN) & (b >= r + BR_MIN))
        # 用 OPEN 而不是 CLOSE：目標是切掉細碎的水面反光，不是補縫。
        u8 = cv2.morphologyEx((mask.astype(np.uint8) * 255), cv2.MORPH_OPEN,
                              np.ones((3, 3), np.uint8))
        try:
            cnts = cv2.findContours(u8, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return None

        best, best_w = None, 0
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if h < 6 or h > 45 or w < 60:
                continue
            if w / float(h) < 3.0:
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.62:
                continue
            # 進度條是「橫長條」且相當亮，避免抓到水面零星亮塊
            if float(vv[y:y + h, x:x + w].mean()) < 130:
                continue
            if float(ss[y:y + h, x:x + w].mean()) < 150:
                continue
            if w > best_w:
                best_w, best = w, (x, y, w, h)
        return best

    @staticmethod
    def _has_grey_partner(hh, ss, vv, x, y, w, h, bs, bv, fw):
        """藍條旁邊必須接一段「明顯較暗或明顯不藍」的同高區段。"""
        for side in (1, -1):
            for pad in range(0, 5):
                if side > 0:
                    gx1 = x + w + pad
                    gx2 = min(fw, gx1 + max(24, int(w * 2.2)))
                else:
                    gx2 = x - pad
                    gx1 = max(0, gx2 - max(24, int(w * 2.2)))
                if gx2 - gx1 < 12:
                    continue

                sh = hh[y:y + h, gx1:gx2]
                ss_seg = ss[y:y + h, gx1:gx2]
                vv_seg = vv[y:y + h, gx1:gx2]
                if sh.size == 0:
                    continue

                outer = float(((sh < BLUE_HUE_RANGE[0] - 8)
                               | (sh > BLUE_HUE_RANGE[1] + 8)).mean())
                s_seg = float(ss_seg.mean())
                v_seg = float(vv_seg.mean())

                # 三個色偏下都成立的條件，任一即算灰段
                if outer > 0.5 or s_seg < bs * 0.62 or v_seg < bv * 0.72:
                    return True
        return False

    # ------------------------------------------------------ 驚嘆號
    def _find_bar_luma(self, vv, fw, fh):
        """色偏免疫的條偵測：只用亮度，不看任何色相或通道比值。

        不變量：倒計時條永遠比緊鄰的上下水面暗。
        濾鏡是整體乘性偏移，條/水面的亮度比大致不變，
        所以這個判據在天氣與濾鏡劇烈變化下仍成立。

        作法：以「局部暗區」找候選，再驗證上下方確實較亮。
        """
        # 解析度自適應（與 _find_timer 同一套基準）
        hs_h = fh / 1080.0 if fh > 0 else 1.0
        hs_w = fw / 1920.0 if fw > 0 else 1.0
        hs = max(0.45, min(3.0, max(hs_h, hs_w * 0.85)))
        w_min = max(20, int(40 * hs))
        w_max = max(w_min + 8, int(220 * hs))
        h_min = max(3, int(6 * hs))
        h_max = max(h_min + 2, int(22 * hs))

        # 用「相對暗」的門檻切出條體：低於全畫面亮度中位數的 88%
        med = float(np.median(vv))
        if med < 8:
            return None
        dark = ((vv < med * 0.88) & (vv > 15)).astype(np.uint8) * 255
        dark = cv2.morphologyEx(dark, cv2.MORPH_CLOSE,
                                np.ones((3, 9), np.uint8))
        dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN,
                                np.ones((3, 3), np.uint8))
        try:
            cnts = cv2.findContours(dark, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return None

        best, best_score = None, 0.0
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if not (w_min <= w <= w_max and h_min <= h <= h_max):
                continue
            if fh > 200 and y + h > fh * 0.86:      # 排除底部的經驗條
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.55:
                continue
            # 條必須是細長條
            ratio = w / float(max(1, h))
            if not (4.0 <= ratio <= 30.0):
                continue
            # 上下都要有明顯更亮的水面
            pad = max(5, int(h * 1.6))
            up0 = max(0, y - pad)
            dn1 = min(fh, y + h + pad)
            refs = []
            if y - up0 > 1:
                refs.append(float(np.median(vv[up0:y, x:x + w])))
            if dn1 - (y + h) > 1:
                refs.append(float(np.median(vv[y + h:dn1, x:x + w])))
            if not refs:
                continue
            body = float(np.median(vv[y:y + h, x:x + w]))
            ref = min(refs)
            if ref < 20 or body <= 0:
                continue
            # 條明顯比周圍暗（比值 <= 0.90），且自身不是純黑
            contrast = body / ref
            if contrast > 0.90 or body < 25:
                continue
            score = (1.0 - contrast) * w   # 越暗且越長越好
            if score > best_score:
                best_score = score
                best = (x, y, w, h)
        return best

    def _find_glyph(self, hh, ss, vv, bar, fw, fh, want_mask=False):
        if self.tpl_mask is None:
            return 0.0, None, None

        x, y, w, h = bar
        # 基準色相只能取「亮段」（左側）。整條的中位色相會被右側暗段
        # 拉走（暗段佔比會隨時間變大），導致暖色判定整個失效。
        lw = max(4, int(w * 0.40))
        blue_h = float(np.median(hh[y:y + h, x:x + lw]))

        # 搜尋範圍：以條為中心、上下都留出足夠空間。
        # 驚嘆號可能畫在條的上方（實機）也可能是條本身的一部分，
        # 不能像舊版那樣只往上找一個比模板還矮的框。
        tw_max = int(self.tpl_mask.shape[1] * 2.0)
        th_max = int(self.tpl_mask.shape[0] * 2.0)
        pad_x = int(w * 0.45) + tw_max // 4
        x1 = max(0, x - pad_x)
        x2 = min(fw, x + w + pad_x)
        y1 = max(0, y - th_max - int(h * 2))
        y2 = min(fh, y + h + th_max)
        if x2 <= x1 or y2 <= y1:
            return 0.0, None, None

        # 效能關鍵：暖色遮罩只在 ROI 內計算。
        # 原本在整個畫面上算（delta 125ms + 布林 261ms），但真正需要的
        # 只有條周圍這塊 229x403，全幀等於浪費約 22 倍算力。
        # ROI 是從全幀切出來的視圖，切片不複製，成本可忽略。
        hh_r = hh[y1:y2, x1:x2]
        ss_r = ss[y1:y2, x1:x2]
        vv_r = vv[y1:y2, x1:x2]

        # 相對色相：明顯比本幀的藍色更暖（這個關係在所有濾鏡下都成立）。
        # 飽和／亮度用低絕對門檻 45/70：實測在 7 種色偏下命中率都 >0.9，
        # 而「無驚嘆號」畫面最高只到 0.18，間距 0.73。
        delta = (blue_h - hh_r.astype(np.int16)) % 180
        warm = ((delta >= 32) & (delta <= 128)
                & (ss_r >= 45) & (vv_r >= 70))

        roi = cv2.morphologyEx((warm.astype(np.uint8) * 255), cv2.MORPH_OPEN,
                               np.ones((2, 2), np.uint8))
        if roi.size == 0:
            return 0.0, None, None

        # 只有除錯顯示需要「整張畫面的遮罩」；一般偵測不回填，省一次
        # 全幀配置與拷貝。回填後座標系與全幀一致，呼叫端不用改。
        warm_u8 = None
        if want_mask:
            warm_u8 = np.zeros((fh, fw), np.uint8)
            warm_u8[y1:y2, x1:x2] = roi

        th0, tw0 = self.tpl_mask.shape

        # 尺度搜尋是整個迴圈裡最貴的一步（16 個尺度約 110ms/幀）。
        # 實機上驚嘆號的尺寸在連續幀之間幾乎不變，所以先用上一幀的尺度
        # 在窄帶內搜；分數明顯偏低才退回全範圍的粗→細搜尋。
        if self._last_scale is not None:
            s0 = self._last_scale
            band = np.arange(max(0.22, s0 - 0.12), min(2.1, s0 + 0.14), 0.06)
            score, box = self._search_scales(roi, x1, y1, band)
            # 只有「很確定」才走這條捷徑。只是勉強過門檻就退回完整搜尋，
            # 否則一次錯判會把尺度鎖死在錯的地方（例如 0.7 幀後跳 1.0），
            # 之後每一幀都在錯的窄帶裡搜，分數再也回不到 0.9。
            if score >= STICKY_SCALE_CONFIDENCE:
                self._last_scale = box[2] / float(tw0)
                return score, box, warm_u8
            self._last_scale = None

        # 粗搜：先在縮小一半的遮罩上找尺度（約 5ms）。
        half = cv2.resize(roi, (max(1, roi.shape[1] // 2),
                                max(1, roi.shape[0] // 2)),
                          interpolation=cv2.INTER_AREA)
        half = np.where(half > 127, 255, 0).astype(np.uint8)
        coarse, c_box = self._search_scales(
            half, 0, 0, np.arange(0.30, 2.05, 0.2) / 2.0)
        if c_box is None:
            self._last_scale = None
            return 0.0, None, warm_u8

        # 三段式判定（與參考專案「低門檻先篩、只在邊界才升級」同構）：
        # 粗搜分數在 7 種色偏 × 3 種尺度下的實測分佈是
        #   有 !! 最低 0.729 ／ 無 !! 最高 0.202（間距 0.527）
        # 中間的不確定區非常窄。只有落在這段才付全解析度細修的代價
        # （約 40ms），其餘情況單靠一半解析度就足以定案。
        # 這是等待上鉤階段每幀成本的關鍵：常態的「無 !!」直接低分拒否，
        # 不再每幀跑完 11 個尺寸的全解析度搜尋。
        coarse_box = (x1 + c_box[0] * 2, y1 + c_box[1] * 2,
                      c_box[2] * 2, c_box[3] * 2)
        thresh = float(self.match_threshold)
        hi = max(thresh + 0.16, COARSE_ACCEPT)
        lo = min(thresh - 0.15, COARSE_REJECT)
        if coarse >= hi:
            self._last_scale = coarse_box[2] / float(tw0)
            return coarse, coarse_box, warm_u8
        if coarse <= lo:
            self._last_scale = None
            return coarse, None, warm_u8

        # 細修時直接列舉「整數像素寬度」，而不是按比例取樣。
        # 比例取樣很容易剛好跳過正確尺寸（例如 0.97 而不是 1.0），
        # 讓分數從 0.95 掉到 0.67。
        tw_est = int(round(tw0 * (c_box[2] / float(tw0) * 2.0)))
        sizes = []
        for tw in range(max(8, tw_est - 5), tw_est + 6):
            th = max(8, int(round(tw * th0 / float(tw0))))
            sizes.append((tw, th))
        r_score, r_box = self._search_sizes(roi, x1, y1, sizes)
        if r_score >= coarse:
            best_score, best_box = r_score, r_box
        else:
            best_score = coarse
            best_box = coarse_box

        # 只有「確實命中」才記住尺度。低分結果記住會讓下一幀只搜錯的窄帶。
        self._last_scale = (best_box[2] / float(tw0)
                           if best_box and best_score >= thresh
                           else None)
        return best_score, best_box, warm_u8

    # ------------------------------------------------------ 全域 !! 備援
    def _global_threshold(self):
        """全域備援路徑的門檻：比正常路徑更嚴，避免畫面上暖色物體誤觸發。"""
        return min(0.85, max(0.55, float(self.match_threshold) + 0.12))

    def _find_glyph_global(self, hh, ss, vv, fw, fh):
        """不依賴倒計時條的驚嘆號偵測（使用者的「保險」需求）。

        與 _find_glyph 的差異：
          • 不需要 bar 提供基準色相，因此條丟失／跑偏時仍可運作。
          • 改用「模板形狀（TM_CCOEFF_NORMED）+ 暖色比例」雙重條件，
            形狀相似但顏色不對（例如白色 UI、灰色字）會被否決。
          • 門檻提高為 _global_threshold()，並要求暖色像素占比足夠。

        做法：
          1) 暖色遮罩：H 落在紅／橙／黃帶、且有一定飽和與亮度。
             這是「絕對色相」，但僅用於產生候選區域，不做最終判定，
             因此色偏影響有限；最終判定靠形狀相關係數。
          2) 對暖色遮罩做連通域，取每個候選的外接框（含少量外擴）。
          3) 在候選 ROI 內用多尺度模板匹配 + _stroke_score 形狀驗證。
        """
        if self.tpl_mask is None or fw < 16 or fh < 16:
            return 0.0, None, None

        # 暖色（紅／橙／黃／黃綠）：只排除藍／青帶（H≈82~128）。
        # 夜間驚嘆號 H≈55、綠霧 H≈39 都在這個範圍內，
        # 若只取 H<=35 會漏檢；這裡僅用來產生候選，最終由形狀判定。
        hue = hh.astype(np.int16)
        warm_hue = ((hue <= 70) | (hue >= 150))
        warm = warm_hue & (ss >= 70) & (vv >= 90)
        try:
            mask = warm.astype(np.uint8) * 255
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                    np.ones((3, 3), np.uint8))
            cnts = cv2.findContours(mask, cv2.RETR_EXTERNAL,
                                    cv2.CHAIN_APPROX_SIMPLE)[0]
        except Exception:
            return 0.0, None, None
        if not cnts:
            return 0.0, None, None

        th0, tw0 = self.tpl_mask.shape
        best_score, best_box = 0.0, None
        best_density = 0.0

        # 依面積由大到小檢查，最多 12 個候選，控制成本。
        boxes = []
        for cnt in cnts:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 6 or h < 6:
                continue
            if w > fw * 0.5 or h > fh * 0.5:
                continue
            if cv2.contourArea(cnt) / float(w * h) < 0.20:
                continue
            boxes.append((w * h, x, y, w, h))
        if not boxes:
            return 0.0, None, None
        boxes.sort(reverse=True)

        for _, x, y, w, h in boxes[:12]:
            # 外擴：模板可能包含候選框外的一小部分（例如 !! 的點）
            pad = max(4, int(max(w, h) * 0.55))
            x1 = max(0, x - pad)
            y1 = max(0, y - pad)
            x2 = min(fw, x + w + pad)
            y2 = min(fh, y + h + pad)
            if x2 - x1 < 8 or y2 - y1 < 8:
                continue

            roi = (warm[y1:y2, x1:x2].astype(np.uint8) * 255)
            roi = cv2.morphologyEx(roi, cv2.MORPH_OPEN,
                                   np.ones((2, 2), np.uint8))
            if int(roi.sum()) < 255 * 20:
                continue

            # 模板尺寸範圍：以候選框大小為中心，上下各留 2.2 倍。
            base = max(w, h)
            sizes = []
            for k in (0.55, 0.70, 0.85, 1.0, 1.20, 1.45, 1.75):
                tw = int(base * k)
                if tw < 8:
                    continue
                th = max(8, int(round(tw * th0 / float(tw0))))
                sizes.append((tw, th))
            if not sizes:
                continue

            sc, bx = self._search_sizes(roi, x1, y1, sizes)
            if sc <= best_score:
                continue

            # 密度驗證：候選框內暖色像素占比必須像「筆畫」而不是實心色塊。
            # !! 由兩條豎筆組成，密度約 0.2~0.6；實心招牌／燈籠接近 1.0。
            gx, gy, gw, gh = bx
            sub = warm[gy:gy + gh, gx:gx + gw]
            density = float(sub.mean()) if sub.size else 0.0
            if density > 0.75:
                continue

            best_score, best_box = sc, bx
            best_density = density

        _ = best_density
        return best_score, best_box, None

    def _search_scales(self, roi, x1, y1, scales):
        best_score, best_box = 0.0, None
        th0, tw0 = self.tpl_mask.shape
        rh, rw = roi.shape[:2]
        for scale in scales:
            tw = int(tw0 * scale)
            th = int(th0 * scale)
            if tw < 8 or th < 8 or tw >= rw or th >= rh:
                continue
            tmpl = self._scaled_template(tw, th)
            res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val <= best_score * 0.6:
                continue
            # 形狀驗證：!! 必須是「兩條等高的豎筆 + 下方一點」。
            # 單純的暖色招牌／橘色燈籠是實心色塊，欄位剖面是平的，過不了這一關。
            shape = self._stroke_score(roi, max_loc, tw, th)
            score = float(max_val) * shape
            if score > best_score:
                best_score = score
                best_box = (x1 + max_loc[0], y1 + max_loc[1], tw, th)
        return best_score, best_box

    def _search_sizes(self, roi, x1, y1, sizes):
        best_score, best_box = 0.0, None
        rh, rw = roi.shape[:2]
        for tw, th in sizes:
            if tw < 8 or th < 8 or tw >= rw or th >= rh:
                continue
            tmpl = self._scaled_template(tw, th)
            res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
            if max_val <= best_score * 0.6:
                continue
            shape = self._stroke_score(roi, max_loc, tw, th)
            score = float(max_val) * shape
            if score > best_score:
                best_score = score
                best_box = (x1 + max_loc[0], y1 + max_loc[1], tw, th)
        return best_score, best_box

    def _scaled_template(self, tw, th):
        key = (tw, th)
        cached = self._tpl_cache.get(key)
        if cached is None:
            cached = cv2.resize(self.tpl_mask, (tw, th),
                                interpolation=cv2.INTER_NEAREST)
            if len(self._tpl_cache) > 64:
                self._tpl_cache.clear()
            self._tpl_cache[key] = cached
        return cached

    def _gray_struct_score(self, gray, bar, fw, fh):
        """色偏免疫路徑：用灰度結構找驚嘆號。

        TM_CCOEFF_NORMED 對每個候選窗口做均值與方差歸一化，
        所以「整個畫面被某種濾鏡染成暖色／冷色」這類整體偏移
        會被自動抵消，剩下的只有亮暗結構的相似度。

        額外要求：候選區亮度必須明顯高於條體底色。
        實測驚嘆號 V≈252、條體 V≈178、水面 V≈236，
        這個「比條亮」的關係在天氣與濾鏡變化下仍然成立。
        """
        tpl_gray = getattr(self, "tpl_gray", None)
        if tpl_gray is None or gray is None:
            return 0.0, None
        x, y, w, h = bar
        th0, tw0 = tpl_gray.shape
        pad_x = int(w * 0.45) + tw0
        x1 = max(0, x - pad_x)
        x2 = min(fw, x + w + pad_x)
        y1 = max(0, y - th0 * 2 - int(h * 2))
        y2 = min(fh, y + h + th0 * 2)
        roi = gray[y1:y2, x1:x2]
        if roi.size == 0 or roi.shape[0] < 12 or roi.shape[1] < 12:
            return 0.0, None

        lw = max(4, int(w * 0.40))
        body_v = float(np.median(gray[y:y + h, x:x + lw]))
        if body_v < 1:
            return 0.0, None

        best_score, best_box = 0.0, None
        rh, rw = roi.shape[:2]
        if self._last_scale is not None:
            cands = [self._last_scale]
        else:
            cands = [s / 2.0 for s in np.arange(0.40, 2.10, 0.20)]
        for scale in cands:
            tw = int(tw0 * scale)
            th = int(th0 * scale)
            if tw < 8 or th < 8 or tw >= rw or th >= rh:
                continue
            tmpl = self._scaled_template(tw, th)
            if tmpl is None or tmpl.size == 0:
                continue
            try:
                res = cv2.matchTemplate(roi, tmpl, cv2.TM_CCOEFF_NORMED)
                _, max_val, _, max_loc = cv2.minMaxLoc(res)
            except cv2.error:
                continue
            # 門檻必須遠高於「漸層條亮暗邊界」的假分數（實測 0.43~0.47），
            # 否則 0.45 的預設匹配門檻會直接誤觸發。
            if max_val <= 0.62:
                continue
            sx, sy = max_loc
            patch = roi[sy:sy + th, sx:sx + tw]
            if patch.size == 0:
                continue
            cand_v = float(np.percentile(patch, 85))
            if cand_v < body_v * 1.12:
                continue

            # 形狀驗證：沿用色相路徑的「兩條豎筆 + 下方一點」判據。
            # 漸層條的亮暗邊界是單一垂直階躍，過不了這一關。
            gray_bin = (roi > cand_v * 0.72).astype(np.uint8) * 255
            shape = self._stroke_score(gray_bin, max_loc, tw, th)
            if shape < 0.45:
                continue

            # 位置合理性：驚嘆號出現在條的水平中段附近，且不會離條太遠。
            bx = (x1 + sx) - x
            if bx < -w * 0.35 or bx > w * 1.15:
                continue

            score = float(max_val) * (0.55 + 0.45 * shape)
            if score > best_score:
                best_score = score
                best_box = (x1 + sx, y1 + sy, tw, th)
        return best_score, best_box

    def _stroke_score(self, roi, loc, tw, th):
        """回傳 0~1：符合「兩條豎筆 + 底部一點」的程度。"""
        bx, by = loc
        patch = roi[by:by + th, bx:bx + tw] > 0
        if patch.size == 0:
            return 0.0

        tpl = cv2.resize(self.tpl_mask, (tw, th),
                         interpolation=cv2.INTER_NEAREST) > 0
        col_p = patch.mean(axis=0)
        col_t = tpl.mean(axis=0)
        row_p = patch.mean(axis=1)
        row_t = tpl.mean(axis=1)

        def corr(a, b):
            a = a - a.mean()
            b = b - b.mean()
            na = float(np.linalg.norm(a))
            nb = float(np.linalg.norm(b))
            if na < 1e-6 or nb < 1e-6:
                return 0.0
            return float(np.dot(a, b) / (na * nb))

        c = max(0.0, corr(col_p, col_t))
        r = max(0.0, corr(row_p, row_t))

        # 命中率：印章區內的暖色比例不該遠低於模板本身
        fill = min(1.0, float(patch.mean()) / max(1e-6, float(tpl.mean())))

        return 0.45 * c + 0.35 * r + 0.20 * fill


# ======================================================================
#  截圖來源
# ======================================================================
#  Win32 列舉常數（PrintWindow / GDI）
# ======================================================================
_PW_CLIENTONLY = 0x00000001
_PW_RENDERFULLCONTENT = 0x00000002
_SRCCOPY = 0x00CC0020

# WDA_EXCLUDEFROMCAPTURE：Win10 2004 (19041+) 起支援，讓視窗「不被任何螢幕擷取」。
# 本機為 19043，可用。效果等同該視窗在 DXGI/mss/錄影中消失。
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GA_ROOT = 2
_GW_HWNDPREV = 3
_GW_HWNDNEXT = 2

# 這些視窗類別沒有內容、或本身就是桌面，不需視為遮擋物
_SHELL_CLASSES = {
    "Shell_TrayWnd", "Progman", "WorkerW", "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow", "TaskListThumbnailWnd",
    "ForegroundStaging",
}


def cheap_mean(img):
    """快速估算亮度平均值（降取樣，約省 20 倍時間）。

    只用來判斷「是不是全黑暖機幀」，不需要精確值。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return 0.0
    sy = max(1, img.shape[0] // 24)
    sx = max(1, img.shape[1] // 24)
    return float(img[::sy, ::sx].mean())


def image_stats(img, sample=96):
    """回傳 (mean, std, 唯一色數)，全部在降取樣後的縮圖上計算。

    純色畫面（std≈0、唯一色 1）代表擷取失敗 —— 這是本機 PrintWindow 的典型症狀
    （回傳整片灰 mean≈31），必須視為「無效畫面」而不是有效畫面。

    效能：原本對整張 1920x1001 做 mean()/std()/np.unique，實測 25~44ms，
    而且每幀都跑（grab_vrchat 的驗證步驟），是抓圖延遲的主要來源之一。
    這裡先縮到約 sample x sample 再算：判斷「是否純色」這種粗糙問題
    用不到全解析度，統計量在縮圖上完全等價。
    """
    if img is None or getattr(img, "size", 0) == 0:
        return 0.0, 0.0, 0
    h, w = img.shape[:2]
    sy = max(1, h // sample)
    sx = max(1, w // sample)
    small = img[::sy, ::sx]
    if small.size == 0:
        small = img
    m = float(small.mean())
    s = float(small.std())
    try:
        flat = (small.reshape(-1, small.shape[2]) if small.ndim == 3
                else small.reshape(-1, 1)).astype(np.uint32)
        if flat.shape[1] >= 3:
            packed = (flat[:, 0] << 16) | (flat[:, 1] << 8) | flat[:, 2]
        else:
            packed = flat[:, 0]
        uniq = int(np.unique(packed).size)
    except Exception:
        uniq = 0
    return m, s, uniq


def is_valid_image(img):
    """嚴格驗證：不是黑畫面、不是純色、有足夠顏色變化，才算真的擷取到內容。"""
    m, s, uniq = image_stats(img)
    return m > 5.0 and s > 3.0 and uniq > 16


def enable_capture_exclusion(hwnd):
    """讓指定視窗不被螢幕擷取（DXGI / mss / 錄影都看不到它）。

    成功後工具視窗本身不會蓋住 VRChat 的擷取結果，是本專案最關鍵的一步。
    """
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        root = user32.GetAncestor(ctypes.wintypes.HWND(int(hwnd)), _GA_ROOT) or hwnd
        ok = bool(user32.SetWindowDisplayAffinity(
            ctypes.wintypes.HWND(int(root)), _WDA_EXCLUDEFROMCAPTURE))
        return ok
    except Exception:
        return False


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("rcMonitor", ctypes.wintypes.RECT),
        ("rcWork", ctypes.wintypes.RECT),
        ("dwFlags", ctypes.wintypes.DWORD),
    ]


class ScreenSource:
    """取得 VRChat 畫面。

    兩種擷取來源（可在 UI 切換）：
      • printwindow：直接截取 VRChat 視窗客戶區（PrintWindow API），
                     天然無視任何視窗遮擋，不需視窗在前台，
                     不需管理員權限（推薦）。
      • screen：mss / DXGI 螢幕擷取，最快最穩，但被遮擋就抓不到。

    其他實測結論（勿再重探）：
      • SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) 對本工具自己的視窗有效，
        讓工具蓋在 VRChat 前面也不會污染 mss / BitBlt / DXGI 的擷取結果。
      • OSC 送輸入不需要視窗焦點，所以 VRChat 被遮擋或在背景都能正常操作。
    """

    def __init__(self, log=None, base_dir=None):
        self.log = log or (lambda msg: None)
        self.base_dir = base_dir or os.path.dirname(
            os.path.abspath(__file__))
        self.hwnd = None
        self.latest = None
        self.latest_time = 0.0
        self._lock = threading.Lock()

        # PrintWindow 可用性快取：None=未測試，True=可用，False=不可用
        self._pw_available = None
        self._pw_tested_hwnd = None
        self._pw_retest_at = 0.0      # 不可用時，下次允許重測的時間點
        self._pw_log_state = None     # 日誌去重：None/ok/fail

        # DXGI
        self._dxgi = None
        self._dxgi_index = None
        self._dxgi_monitor_rect = None
        self._dxgi_fail_count = 0

        # 最後一張有效畫面（DXGI 偶爾掉幀時不要讓預覽閃空白）
        self._last_good = None
        self._last_good_rect = None
        self._client_size = None

        # mss 備援（已實測：同樣會被 WDA_EXCLUDEFROMCAPTURE 排除）
        # 注意：mss 實例是「執行緒本地」的，不可跨執行緒共用，
        # 所以每個執行緒各自持有自己的實例。
        self._mss_local = threading.local()
        self._backend = None
        self._last_backend = None
        self._dxgi_warn_t = 0.0

        # 這些視窗不被視為遮擋物（本工具自己）
        self.exclude_hwnds = set()

        # 與 Settings 的預設一致：D-008 實測 PrintWindow 對 VRChat 無效，故預設 screen。
        self.capture_source = "screen"
        self._last_focus = 0.0
        self._prev_foreground = None
        self._last_occl_check = 0.0
        self._occl_clear = True
        self._warned_occluders = False
        # 本工具視窗是否已成功排除於擷取之外（True 就不用管遮擋）。
        # 這是跨執行緒讀寫的旗標，GIL 下單一 bool 讀寫是安全的。
        self._capture_excluded = False

        # 舊介面相容
        self.capture = None
        self._control = None

    def set_capture_excluded(self, ok):
        """由 UI 執行緒呼叫，告訴擷取層「工具視窗已對擷取透明」。"""
        self._capture_excluded = bool(ok)
        # 排除生效時，遮擋狀態一律視為乾淨，避免誤判卡住狀態機
        if ok:
            self._occl_clear = True
            self._warned_occluders = False

    def set_exclude_window(self, hwnd):
        """登記「不該出現在擷取結果裡」的視窗（本工具主視窗）。"""
        try:
            user32 = ctypes.windll.user32
            root = user32.GetAncestor(ctypes.wintypes.HWND(int(hwnd)), _GA_ROOT) or hwnd
            self.exclude_hwnds.add(int(root))
        except Exception:
            try:
                self.exclude_hwnds.add(int(hwnd))
            except Exception:
                pass

    # ---------------------------------------------------------- 視窗
    @staticmethod
    def find_vrchat_hwnd():
        if not HAS_WIN32:
            return None

        # ── 方案 1：透過 psutil 找 VRChat 進程 PID ──
        pids = set()
        try:
            if psutil is not None:
                for proc in psutil.process_iter(["pid", "name"]):
                    name = (proc.info.get("name") or "").lower()
                    if VRCHAT_PROC in name:
                        pids.add(proc.info["pid"])
        except Exception:
            pass

        # ── 方案 2：若 psutil 失敗，直接用視窗標題/類別名匹配 ──
        #     VRChat 的主視窗標題通常是 "VRChat"，類別是 "UnityWndClass"
        use_pid_filter = len(pids) > 0

        found = []

        def enum_cb(hwnd, _):
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                title = win32gui.GetWindowText(hwnd)
                if not title:
                    return True
                # 先用標題/類別快速過濾（不依賴 PID）
                if "vrchat" not in title.lower():
                    # 有些情況標題可能是 "VRChat" 但類別更可靠
                    class_name = win32gui.GetClassName(hwnd)
                    if class_name != "UnityWndClass":
                        return True
                # 若有 PID 列表，再做 PID 驗證
                if use_pid_filter:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    if pid not in pids:
                        return True
                cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
                area = max(0, cr - cl) * max(0, cb - ct)
                if area <= 0:
                    return True
                found.append((area, hwnd))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(enum_cb, None)
        except Exception:
            pass
        if not found:
            return None
        found.sort(reverse=True)
        return found[0][1]

    def ensure_window(self):
        if self.hwnd and HAS_WIN32 and win32gui.IsWindow(self.hwnd):
            return self.hwnd
        self.hwnd = self.find_vrchat_hwnd()
        return self.hwnd

    # ---------------------------------------------------------- 幾何
    def client_rect_on_screen(self, hwnd=None):
        """VRChat 客戶區在「虛擬桌面」上的矩形 (x, y, w, h)，失敗回 None。"""
        hwnd = hwnd or self.ensure_window()
        if not hwnd or not HAS_WIN32:
            return None
        try:
            l, t, r, b = win32gui.GetClientRect(hwnd)
            w, h = r - l, b - t
            if w <= 0 or h <= 0:
                return None
            px, py = win32gui.ClientToScreen(hwnd, (0, 0))
            return (int(px), int(py), int(w), int(h))
        except Exception:
            return None

    @staticmethod
    def _monitors():
        """列出所有螢幕的 (index_1based, (x, y, w, h))，依左到右排序。"""
        out = []
        if not HAS_WIN32:
            return out
        try:
            user32 = ctypes.windll.user32
            lst = []

            def cb(hmon, hdc, lprc, data):
                lst.append((int(lprc.contents.left), int(lprc.contents.top),
                            int(lprc.contents.right - lprc.contents.left),
                            int(lprc.contents.bottom - lprc.contents.top)))
                return 1

            PROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.wintypes.HMONITOR,
                                      ctypes.wintypes.HDC,
                                      ctypes.POINTER(ctypes.wintypes.RECT),
                                      ctypes.wintypes.LPARAM)
            user32.EnumDisplayMonitors(None, None, PROC(cb), 0)
            lst.sort(key=lambda r: r[0])
            for i, r in enumerate(lst, start=1):
                out.append((i, r))
        except Exception:
            try:
                dc = win32gui.GetDC(0)
                w = win32gui.GetDeviceCaps(dc, 8)
                h = win32gui.GetDeviceCaps(dc, 10)
                win32gui.ReleaseDC(0, dc)
                if w > 0 and h > 0:
                    out.append((1, (0, 0, int(w), int(h))))
            except Exception:
                pass
        return out

    def _monitor_for_rect(self, rect):
        """找出與 rect 重疊面積最大的螢幕，回傳 (index, monitor_rect)。"""
        mx, my, mw, mh = rect
        best, best_area = None, 0
        for idx, (x, y, w, h) in self._monitors():
            ox = max(0, min(mx + mw, x + w) - max(mx, x))
            oy = max(0, min(my + mh, y + h) - max(my, y))
            area = ox * oy
            if area > best_area:
                best, best_area = (idx, (x, y, w, h)), area
        if best is None:
            mons = self._monitors()
            if mons:
                return mons[0]
        return best

    # ---------------------------------------------------------- PrintWindow (僅嚴格驗證後採用)
    def _grab_printwindow_raw(self, hwnd):
        """用 ctypes/GDI 呼叫 PrintWindow，回傳 BGR numpy 陣列或 None。"""
        if not hwnd or not HAS_WIN32:
            return None
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        rect = ctypes.wintypes.RECT()
        if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
            return None
        w = rect.right - rect.left
        h = rect.bottom - rect.top
        if w <= 0 or h <= 0:
            return None

        wDC = user32.GetDC(hwnd)
        if not wDC:
            return None
        mDC = gdi32.CreateCompatibleDC(wDC)
        if not mDC:
            user32.ReleaseDC(hwnd, wDC)
            return None
        bmp = gdi32.CreateCompatibleBitmap(wDC, w, h)
        if not bmp:
            gdi32.DeleteDC(mDC)
            user32.ReleaseDC(hwnd, wDC)
            return None
        old_bmp = gdi32.SelectObject(mDC, bmp)

        try:
            user32.PrintWindow(hwnd, mDC, _PW_CLIENTONLY | _PW_RENDERFULLCONTENT)

            bmi = _BITMAPINFOHEADER()
            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.biWidth = w
            bmi.biHeight = -h  # 負值 = 自上而下（正常方向）
            bmi.biPlanes = 1
            bmi.biBitCount = 32
            bmi.biCompression = 0  # BI_RGB

            buf = ctypes.create_string_buffer(w * h * 4)
            got = gdi32.GetDIBits(
                mDC, bmp, 0, h, buf, ctypes.byref(bmi), 0  # DIB_RGB_COLORS
            )
            if got == 0:
                return None

            img = np.frombuffer(buf, dtype=np.uint8).reshape((h, w, 4))
            return img[:, :, :3].copy()
        finally:
            try:
                if old_bmp:
                    gdi32.SelectObject(mDC, old_bmp)
                if bmp:
                    gdi32.DeleteObject(bmp)
                if mDC:
                    gdi32.DeleteDC(mDC)
                user32.ReleaseDC(hwnd, wDC)
            except Exception:
                pass

    def _test_printwindow(self, hwnd) -> bool:
        """測試 PrintWindow 是否能拿到「有內容」的畫面。

        ⚠️ 這裡**必須**和 `grab_printwindow` 用同一套標準（`is_valid_image`）。
        舊版只判斷 `img is not None`，可是 `GetDIBits` 對全黑畫面回傳的是
        「一整片 0 的陣列」而不是 None，於是測試永遠通過 → 啟動時印
        「✅ PrintWindow 可用」→ 同一輪真正抓圖時又被 `is_valid_image`
        打回 → 再印「回傳空白」。使用者會看到自相矛盾的兩行，
        誤以為程式時好時壞（實測本機 4 個視窗全部 mean=0.00 std=0.00
        uniq=1 卻都被判為可用，見 `_pw_diag.py`）。

        代價：暗場景真的可能被判為不可用 → 退回 mss。但這是既有
        `grab_printwindow` 本來就會做的判斷，測試端假裝通過只會製造
        錯誤訊息，沒有好處。
        """
        img = self._grab_printwindow_raw(hwnd)
        if img is None:
            return False
        return is_valid_image(img)

    def grab_printwindow(self, allow_test=True):
        """僅截取 VRChat 視窗客戶區（PrintWindow 直接讀取渲染輸出，不受遮擋影響）。

        只要 _grab_printwindow_raw 回傳非 None，就直接回傳圖片；
        不做 is_valid_image 嚴格驗證，避免把合法的暗畫面誤判為不可用，
        導致退回 mss/DXGI 而被其他視窗遮擋後無法擷取。
        """
        hwnd = self.ensure_window()
        if not hwnd:
            return None

        if self._pw_available is None or self._pw_tested_hwnd != hwnd:
            if not allow_test:
                return None
            self._pw_tested_hwnd = hwnd
            self._pw_available = self._test_printwindow(hwnd)
            self._pw_retest_at = 0.0
            if self._pw_available:
                self._log_pw_once("ok", "log_pw_ok")
            else:
                # 實測 VRChat（Unity/D3D11）的 PrintWindow 一律回傳空白，
                # 這不是暫時性失敗。記錄下來並在 30 秒後才重試，
                # 避免每一幀都白跑一次無效 API（又是 worker 熱路徑）。
                self._pw_retest_at = time.time() + 30.0
                self._log_pw_once("fail", "log_pw_unavailable")

        if not self._pw_available:
            # 失敗後短時間內不再嘗試；逾時才允許重測（例如遊戲重啟）。
            if not allow_test or time.time() < self._pw_retest_at:
                return None
            self._pw_available = None
            self._pw_tested_hwnd = None
            return None

        img = self._grab_printwindow_raw(hwnd)
        if img is not None and is_valid_image(img):
            return img
        # PrintWindow 回傳的圖片若為 None 或全黑（Unity/DirectX 常見），
        # 不視為可用，讓上層 full_frame 降級到 mss/DXGI 備援。
        #
        # 關鍵：這裡**必須**同時設定重試時間。舊版只把 _pw_available 設為
        # False 卻讓 _pw_retest_at 停留在 0.0，於是下一幀立刻判定「已逾時」
        # → 重置成 None → 重測 → 又印一次「✅ PrintWindow 可用」。
        # 結果就是日誌每秒被這行洗版、使用者看不到其他訊息。
        self._pw_available = False
        self._pw_retest_at = time.time() + 30.0
        self._log_pw_once("fail", "log_pw_blank")
        return None

    def _log_pw_once(self, kind, message):
        """PrintWindow 狀態只在「狀態真的改變」時記錄一次，避免刷屏。

        使用者回報：日誌一直被「PrintWindow 可用」洗版，其他訊息被頂走。
        原本每個探測週期都印一次，30 秒一次仍嫌吵；改成同一狀態只印一次，
        只有 ok ↔ fail 之間真的翻轉時才再印。

        `message` 收的是**多語系 key**（如 `log_pw_blank`），不是中文字面，
        這樣切換語言時這幾行也會跟著變。
        """
        if getattr(self, "_pw_log_state", None) == kind:
            return
        self._pw_log_state = kind
        self.log(self.t(message))

    # ---------------------------------------------------------- DXGI 桌面擷取（主要）
    def _ensure_dxgi(self, rect):
        """建立/重建 DXGI session，並鎖定 rect 所在的螢幕。"""
        if not HAS_DXGI:
            return None
        mon = self._monitor_for_rect(rect)
        if mon is None:
            return None
        idx, mon_rect = mon
        if self._dxgi is not None and self._dxgi_index == idx:
            return self._dxgi
        # 換螢幕 → 重建
        self._dxgi = None
        self._dxgi_index = None
        self._dxgi_monitor_rect = None
        last = None
        for attempt in range(2):
            try:
                self._dxgi = DxgiDuplicationSession(monitor_index=idx)
                self._dxgi_index = idx
                self._dxgi_monitor_rect = mon_rect
                self._dxgi_fail_count = 0
                return self._dxgi
            except Exception as exc:
                last = exc
                self._dxgi = None
                time.sleep(0.15)
        if last is not None:
            self.log(f"⚠️ DXGI 初始化失敗（螢幕 {idx}）：{last}")
        return None

    def _grab_dxgi_desktop(self, rect):
        """DXGI 抓整個螢幕，回傳 (frame, monitor_rect) 或 (None, None)。

        暖機只在「剛建立 session」時做；已連線時只取一幀，
        否則每次呼叫都會多消耗好幾幀，實測會從 10ms 掉到 57ms。
        """
        fresh = (self._dxgi is None) or (self._dxgi_index !=
                                         (self._monitor_for_rect(rect) or (None,))[0])
        dxgi = self._ensure_dxgi(rect)
        if dxgi is None:
            return None, None
        mon_rect = self._dxgi_monitor_rect

        tries = 8 if fresh else 2
        for i in range(tries):
            try:
                frame = dxgi.acquire_frame(120)
            except Exception as exc:
                self._dxgi_fail_count += 1
                if self._dxgi_fail_count >= 3:
                    self.log(f"⚠️ DXGI 擷取異常，重建連線：{exc}")
                    self._dxgi = None
                    self._dxgi_index = None
                return None, None
            if frame is None:
                continue
            try:
                img = frame.to_bgr()
            except Exception:
                continue
            # 暖機時前幾幀可能是全黑；用降取樣估算即可
            if cheap_mean(img) <= 1.0:
                continue
            self._dxgi_fail_count = 0
            # 不複製：DXGI 的 buffer 在下一幀前都有效，呼叫端會自己 copy
            return img[:, :, :3], mon_rect
        # 連續拿不到幀 → 這個環境的 DXGI 暫時不可用（實測會發生）
        self._dxgi = None
        self._dxgi_index = None
        now = time.time()
        if now - self._dxgi_warn_t > 30.0:
            self._dxgi_warn_t = now
            self.log("ℹ️ DXGI 連續取不到幀，改用 mss 螢幕擷取"
                     "（同樣不會拍到本工具視窗）。")
        return None, None

    # ---------------------------------------------------------- mss 備援
    def _grab_mss_rect(self, rect, roi=None):
        """用 mss 抓「螢幕座標矩形」，回傳 BGR numpy 陣列或 None。

        mss 有兩個好處：速度穩定（約 5-10ms）、且實測同樣遵守
        WDA_EXCLUDEFROMCAPTURE，所以工具視窗不會污染畫面。

        重要：mss 實例是執行緒本地的，不可跨執行緒共用。
        （UI 預覽與釣魚主迴圈會同時抓圖，共用會抓錯畫面甚至崩潰。）
        """
        if mss is None:
            return None
        target = rect
        if roi is not None:
            rx, ry, rw, rh = roi
            target = (rect[0] + int(rx), rect[1] + int(ry),
                      int(rw), int(rh))
        x, y, w, h = (int(v) for v in target)
        if w < 4 or h < 4:
            return None
        try:
            sct = getattr(self._mss_local, "sct", None)
            if sct is None:
                sct = mss.mss()
                self._mss_local.sct = sct
            shot = np.asarray(sct.grab(
                {"left": x, "top": y, "width": w, "height": h}))
            return shot[:, :, :3].copy()
        except Exception:
            try:
                self._mss_local.sct = None
            except Exception:
                pass
            return None

    def _crop_screen_rect(self, full, mon_rect, rect):
        """把「螢幕座標矩形」換算成 full 影像內的索引並裁切。

        DXGI 給的永遠是「實體像素」，而視窗矩形在 DPI 未完全一致的情況下
        可能是虛擬化座標。這裡用「實際幀尺寸 vs 監視器矩形」的比值校正，
        避免 125%/150% 縮放時裁到錯的位置。
        """
        mx, my, mw, mh = mon_rect
        x, y, w, h = rect
        fh, fw = full.shape[:2]

        # DPI 校正：幀比監視器矩形大/小時，等比例換算
        kx = fw / float(mw) if mw else 1.0
        ky = fh / float(mh) if mh else 1.0
        rx = (x - mx) * kx
        ry = (y - my) * ky
        rw = w * kx
        rh = h * ky

        x0, y0 = int(max(0, round(rx))), int(max(0, round(ry)))
        x1 = int(min(fw, round(rx + rw)))
        y1 = int(min(fh, round(ry + rh)))
        if x1 - x0 < 4 or y1 - y0 < 4:
            return None
        return full[y0:y1, x0:x1].copy()

    def grab_vrchat(self, require_clear=True, roi=None):
        """擷取 VRChat 客戶區（可只裁出 roi）。

        順序：PrintWindow（**僅當使用者選了 printwindow**）→ mss/DXGI。
        PrintWindow 直接讀取視窗的渲染輸出，因此「被任何其他程式蓋住」
        都不影響，不需要管理員權限。mss/DXGI 僅做備援，
        兩者都只能抓「螢幕上看得到的東西」，被完全遮擋就失效。

        注意：以前這裡**無條件**先試 PrintWindow，導致使用者明明選了
        「螢幕擷取」，每次啟動仍會探測一次 PrintWindow 並印出失敗提示。
        D-008 已實測 VRChat 的 PrintWindow 一律回傳空白，所以那個探測
        純屬浪費，還會讓使用者誤以為出錯。現在改成尊重 capture_source。
        """
        hwnd = self.ensure_window()
        if not hwnd:
            return None
        rect = self.client_rect_on_screen(hwnd)
        if rect is None:
            return None

        # --- 1) PrintWindow（僅在使用者選擇 printwindow 時）---
        if self.capture_source == "printwindow":
            pw = self.grab_printwindow(allow_test=True)
            if pw is not None:
                self._client_size = (int(rect[2]), int(rect[3]))
                with self._lock:
                    self._last_backend = "PrintWindow"
                    self.latest = pw.copy()
                    self.latest_time = time.time()
                return self._crop_to_roi(pw, roi)

        # --- 2) mss / DXGI 備援（僅能抓看得到的螢幕區域）---
        self._client_size = (int(rect[2]), int(rect[3]))

        crop = None
        backend = None

        # 主要：mss（快、穩、且遵守視窗排除）
        if mss is not None:
            crop = self._grab_mss_rect(rect, roi)
            if crop is not None and cheap_mean(crop) > 1.0:
                backend = "mss"
            else:
                crop = None

        # 備援：DXGI
        if crop is None and HAS_DXGI:
            target = rect
            if roi is not None:
                rx, ry, rw, rh = roi
                target = (rect[0] + int(rx), rect[1] + int(ry),
                          int(rw), int(rh))
            full, mon_rect = self._grab_dxgi_desktop(rect)
            if full is not None:
                c = self._crop_screen_rect(full, mon_rect, target)
                if c is not None and cheap_mean(c) > 1.0:
                    crop = c
                    backend = "DXGI"

        if crop is None:
            # 短暫掉幀時沿用上一張，避免預覽閃爍、狀態機誤判「條消失」
            if (self._last_good is not None and self._last_good_rect == rect
                    and time.time() - self.latest_time < 0.6):
                return self._crop_to_roi(self._last_good, roi)
            return None

        # 完整畫面才做嚴格驗證；小 ROI 可能是純天空/純色，嚴格驗證會誤殺
        if roi is None:
            if not is_valid_image(crop):
                return None
            # 效能：原本對整張畫面 copy() 兩次（_last_good 與 latest），
            # 1920x1001 各約 15~30ms，是抓圖延遲的主要殘留來源。
            # crop 本身已是 _grab_mss_rect 新建的獨立陣列（呼叫端不再持有
            # 其他引用），因此兩個欄位可直接共享同一份，不必再複製。
            with self._lock:
                self._last_good = crop
                self._last_good_rect = rect
                self.latest = crop
                self.latest_time = time.time()
            self._last_backend = backend
            return crop
        self._last_backend = backend
        return crop

    def occluding_windows(self, rect):
        """列出「真正壓在 VRChat 上方」且與 rect 重疊的可見視窗。

        必須照 z-order 由上往下走，遇到 VRChat 就停；否則會把一堆
        「在 VRChat 後面」的全螢幕視窗誤判成遮擋物。
        """
        if not HAS_WIN32:
            return []
        target = self.ensure_window()
        if not target:
            return []
        mx, my, mw, mh = (int(v) for v in rect)
        out = []
        hwnd = None
        try:
            hwnd = win32gui.GetTopWindow(None)
        except Exception:
            return []
        guard = 0
        while hwnd and guard < 6000 and hwnd != target:
            guard += 1
            try:
                nxt = win32gui.GetWindow(hwnd, 2)   # GW_HWNDNEXT（下一層）
            except Exception:
                break
            try:
                if win32gui.IsWindowVisible(hwnd) and hwnd not in self.exclude_hwnds:
                    cls = win32gui.GetClassName(hwnd) or ""
                    if cls not in _SHELL_CLASSES:
                        title = win32gui.GetWindowText(hwnd) or ""
                        ex = win32gui.GetWindowLong(hwnd, -20)   # GWL_EXSTYLE
                        transparent = False
                        if ex & 0x00080000:                       # WS_EX_LAYERED
                            try:
                                if win32gui.GetLayeredWindowAttributes(hwnd)[1] < 60:
                                    transparent = True
                            except Exception:
                                pass
                        if not (ex & 0x00000080) and not transparent:  # TOOLWINDOW
                            l, t, r, b = win32gui.GetWindowRect(hwnd)
                            w, h = r - l, b - t
                            if w > 16 and h > 16 and not (
                                    r <= mx or l >= mx + mw
                                    or b <= my or t >= my + mh):
                                out.append((hwnd, title or cls,
                                            (l, t, w, h)))
            except Exception:
                pass
            hwnd = nxt
        return out

    def raise_no_activate(self):
        """把 VRChat 提到最上層，並在稍後還原原本的前景視窗。

        實測結論（本機 19043）：
          • SetWindowPos / BringWindowToTop 一律 Access Denied (err=5)
          • SetForegroundWindow 成功，且遮擋立刻歸零
        因此只能短暫借用前景，擷取完成後立刻還原使用者的視窗，
        讓「工具視窗在前、遊戲在後」仍然可以自動識別。
        """
        hwnd = self.ensure_window()
        if not hwnd or not HAS_WIN32:
            return False
        try:
            user32 = ctypes.windll.user32
            prev = user32.GetForegroundWindow()
            if prev and int(prev) != int(hwnd):
                self._prev_foreground = int(prev)
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)      # SW_RESTORE
            user32.keybd_event(0x12, 0, 0, 0)     # 繞過前景鎖
            user32.keybd_event(0x12, 0, 2, 0)
            ok = user32.SetForegroundWindow(ctypes.wintypes.HWND(int(hwnd)))
            return bool(ok)
        except Exception:
            return False

    def restore_foreground(self):
        """把前景視窗還原成抬起遊戲之前的那一個。

        保留給需要「短暫借用前景」的情境；目前主流程改用
        「工具視窗置頂 + 遊戲抬高」的組合，不會反覆搶焦點。
        """
        if not HAS_WIN32:
            return
        prev = self._prev_foreground
        self._prev_foreground = None
        if not prev:
            return
        try:
            user32 = ctypes.windll.user32
            if user32.IsWindow(ctypes.wintypes.HWND(int(prev))):
                user32.SetForegroundWindow(ctypes.wintypes.HWND(int(prev)))
        except Exception:
            pass
        return

    def ensure_game_on_top(self, rect=None):
        """遊戲被別的視窗蓋住時，把它抬到最上層（不搶焦點）。

        回傳 (是否乾淨, 遮擋者清單)。
        這是「工具視窗在前、遊戲在後也能自動識別」的真正實作：
        工具視窗本身已被排除於擷取之外，剩下的問題只有「其他程式」，
        而它們只能靠調整 z-order 解決。
        """
        hwnd = self.ensure_window()
        if not hwnd:
            return False, []
        rect = rect or self.client_rect_on_screen(hwnd)
        if rect is None:
            return False, []
        blockers = self.occluding_windows(rect)
        if not blockers:
            return True, []
        now = time.time()
        if now - self._last_focus < 1.5:
            return False, blockers
        self._last_focus = now
        if self.raise_no_activate():
            time.sleep(0.15)
            if not self.occluding_windows(rect):
                return True, []
        return False, blockers

    def focus_vrchat(self, rect=None):
        """把 VRChat 提到最上層。

        注意：本機實測 GetForegroundWindow() 可能仍不是 VRChat，
        但 z-order 確實會改變（擷取內容會變成遊戲畫面）。
        因此這裡用「是否還有視窗壓在上面」來判定成功，而不是前景視窗。
        """
        hwnd = self.ensure_window()
        if not hwnd or not HAS_WIN32:
            return False
        rect = rect or self.client_rect_on_screen(hwnd)
        if rect is None:
            return False
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, 9)          # SW_RESTORE
                time.sleep(0.2)
            user32 = ctypes.windll.user32
            user32.keybd_event(0x12, 0, 0, 0)         # VK_MENU down
            user32.keybd_event(0x12, 0, 2, 0)         # VK_MENU up
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                user32.SetForegroundWindow(ctypes.wintypes.HWND(int(hwnd)))
            try:
                win32gui.BringWindowToTop(hwnd)
            except Exception:
                pass
        except Exception:
            return False

        # 用實際 z-order 驗證：等到沒有視窗壓在遊戲畫面上為止
        for _ in range(8):
            time.sleep(0.12)
            if not self.occluding_windows(rect):
                return True
        return False

    def ensure_unoccluded(self, rect=None):
        """確保擷取時遊戲畫面沒有被遮擋；需要時自動把 VRChat 提到最上層。"""
        hwnd = self.ensure_window()
        if not hwnd:
            return False, []
        rect = rect or self.client_rect_on_screen(hwnd)
        if rect is None:
            return False, []
        blockers = self.occluding_windows(rect)
        if not blockers:
            return True, []
        now = time.time()
        if now - self._last_focus < 2.0:
            return False, blockers
        self._last_focus = now
        if self.focus_vrchat(rect):
            return True, []
        return False, blockers

    # ---------------------------------------------------------- grab_desktop（相容舊介面，已整合進 grab_vrchat）
    def grab_desktop(self):
        """相容舊介面（已整合進 grab_vrchat）。"""
        return self.grab_vrchat()













    # ---------------------------------------------------------- 對外
    def frame_age(self):
        if self.latest is None:
            return float("inf")
        return time.time() - self.latest_time

    def frame_shape(self):
        """目前 VRChat 客戶區的尺寸 (w, h)，未知則回傳 None。

        注意：這必須是「完整客戶區」尺寸，因為 roi 是相對於客戶區儲存的；
        若回傳裁切後的 roi 尺寸，解析度換算會全部算錯。
        """
        if self._client_size:
            return self._client_size
        with self._lock:
            if self.latest is None:
                return None
            return (self.latest.shape[1], self.latest.shape[0])

    def is_streaming(self):
        return self.frame_age() < 2.0

    # ---------------------------------------------------------- 擷取來源（PrintWindow 主要，螢幕備援）
    def set_capture_source(self, src):
        """切換擷取來源（printwindow / screen）。

        • printwindow：PrintWindow API，能抓到「被任何其他程式蓋住」的 VRChat，
          無需管理員權限（預設，推薦）。
        • screen：mss / DXGI 螢幕擷取，被完全遮擋時可能抓不到。
        """
        src = src if src in ("printwindow", "screen") else "screen"
        if src != self.capture_source:
            self.capture_source = src
        # 注意：PrintWindow 不需要延遲啟動子進程，設定即生效。

    # ---------------------------------------------------------- 擷取主要入口
    def full_frame(self, require_clear=True):
        """取得完整 VRChat 畫面（框選與預覽用）。回傳 (frame, 來源名稱)。

        順序：依 capture_source 決定 —— 選 printwindow 才先試 PrintWindow，
        否則直接走 mss / DXGI。
        """
        # 1) PrintWindow：最乾淨，且無視任何程式遮擋（非只排除本工具視窗）
        if self.capture_source == "printwindow":
            pw = self.grab_printwindow(allow_test=False)
            if pw is not None:
                return pw, "PrintWindow"
        # 2) mss / DXGI（mss 優先，快且穩；被完全遮擋時可能抓不到）
        frame = self.grab_vrchat(require_clear=require_clear)
        if frame is not None:
            return frame, (self._last_backend or "screen")
        # 3) 若使用者強制 printwindow 但失敗，嘗試 mss/DXGI 當最後備援
        if self.capture_source == "printwindow":
            frame = self.grab_vrchat(require_clear=False)
            if frame is not None:
                return frame, (self._last_backend or "screen")
        return None, None

    def get(self, roi):
        """取得（必要時裁切到識別區域）的 VRChat 畫面。

        順序：依 capture_source 決定 —— 選 printwindow 才先試 PrintWindow，
        否則直接走 mss / DXGI。
        """
        # 1) PrintWindow：無視任何程式遮擋
        if self.capture_source == "printwindow":
            pw = self.grab_printwindow(allow_test=False)
            if pw is not None:
                return self._crop_to_roi(pw, roi)
        # 2) mss / DXGI 備援
        return self.grab_vrchat(require_clear=True, roi=roi)

    # ---------------------------------------------------------- 擷取來源

    def _crop_to_roi(self, full, roi):
        if roi is None:
            return full
        x, y, w, h = roi
        x, y = max(0, int(x)), max(0, int(y))
        h2, w2 = full.shape[:2]
        w = min(int(w), w2 - x)
        h = min(int(h), h2 - y)
        if w <= 0 or h <= 0:
            return None
        return full[y:y + h, x:x + w].copy()

    def _is_foreground(self):
        """VRChat 目前是否為前景視窗。"""
        hwnd = self.hwnd
        if not hwnd or not HAS_WIN32:
            return False
        try:
            fg = win32gui.GetForegroundWindow()
            if fg == hwnd:
                return True
            return win32gui.GetAncestor(fg, _GA_ROOT) == hwnd
        except Exception:
            return False

    def stop(self):
        with self._lock:
            self._control = None
            self.capture = None
            self.latest = None
        self._dxgi = None
        self._dxgi_index = None
        # mss 實例是執行緒本地的，這裡只能關掉目前執行緒那個
        try:
            sct = getattr(self._mss_local, "sct", None)
            if sct is not None:
                sct.close()
        except Exception:
            pass
        try:
            self._mss_local.sct = None
        except Exception:
            pass


# ======================================================================
#  GUI
# ======================================================================
class FishingBotApp:
    def __init__(self, root, base_dir, template_path=None):
        self.root = root
        self.base_dir = base_dir
        # ⚠️ 日誌佇列必須最先建立：__init__ 後半段（載入自訓練結果等）就會
        # 呼叫 self.log()，而 log() 需要 _log_queue。1.9.2 之前這兩個屬性
        # 宣告在很後面，導致「config.json 有 train_data 時，啟動即
        # AttributeError: 'FishingBotApp' object has no attribute
        # '_log_queue'」——也就是說，只要上次有存到命中樣本，下次就開不起來。
        self._log_queue = queue.Queue()
        self._latest_log_line = ""
        # 存檔節流用的 job id。必須跟 _log_queue 一樣最早建立：
        # 參數校正路徑（舊 config 缺新參數時）會呼叫 _schedule_save()，
        # 若那時屬性還不存在就 AttributeError，整個程式開不起來。
        self._save_job = None
        self.settings = Settings(os.path.join(base_dir, CONFIG_NAME))
        self.settings.load()

        # 多語言：優先使用設定檔上次選擇，否則跟隨系統語言
        saved_lang = self.settings.params.get("lang")
        if saved_lang and saved_lang in LANGUAGES:
            self._lang = saved_lang
        else:
            self._lang = _detect_system_lang()
        if self._lang not in LANGUAGES:
            self._lang = "zh_cn"

        if template_path is None:
            template_path = os.path.join(base_dir, TEMPLATE_NAME)
        self.detector = Detector(
            template_path,
            match_threshold=float(self.settings.get("match_threshold")),
        )
        self.source = ScreenSource(log=self.log, base_dir=base_dir)
        # 擷取來源固定為 mss，並自動遷移舊 config 的 printwindow（失效設定）
        self._apply_capture_source()
        # 套用已儲存的自訓練設定（預設關閉）與上次保存的訓練結果
        self.detector._adaptive_on = self.settings.get_self_train()
        # 使用者可調的偵測靈敏度：啟動時就套用存檔值
        try:
            Detector.desat_sens = max(
                0.30, min(1.0, float(self.settings.get("desat_sens"))))
            Detector.slant_tol = max(
                1.0, min(3.0, float(self.settings.get("slant_tol"))))
        except (TypeError, ValueError):
            pass
        _saved_train = self.settings.get_train_data()
        if _saved_train:
            try:
                _h, _m = self.detector.import_samples(_saved_train)
                self.log(self.t("train_loaded").format(hits=_h, misses=_m))
            except (ValueError, TypeError):
                pass
        self.osc = SimpleUDPClient("127.0.0.1", 9000)
        self._capture_excluded = None

        self.is_running = False
        self._stop_event = threading.Event()
        self._worker = None
        self._state = "IDLE"
        self._confirm = 0
        self._glyph_confirm = 0
        self._retries = 0
        self._bar_lost_since = None
        self._grab_fails = 0
        self._roi_misses = 0
        self._warned_strip = False
        self._state_t0 = 0.0
        self._auto_stopped = False

        # 是否在監控畫面上疊加色遮罩（除錯用；目前無 UI 開關，預設關閉）。
        # 注意：_bot_loop 會讀取本屬性，若未初始化，worker 一啟動就
        # AttributeError 而靜默死亡 → 監控畫面凍結且無法開始偵測。
        self._show_mask = False

        self._ui_queue = queue.Queue(maxsize=4)
        self._last_image_put = 0.0
        # 訓練結果實時同步（節流）
        self._train_sync_t = 0.0
        self._train_sync_n = -1
        # Debug 窗口左上角的實際幀率（rolling window，最近 30 幀）
        self._fps_time_win = []
        self._fps_value = 0.0

        # Debug 獨立窗口（監控畫面重寫後，僅在這裡顯示即時畫面）
        self._debug_win = None
        self._debug_canvas = None
        self._debug_photo = None
        self._debug_after_id = None
        # 純 Python 旗標：worker thread 只能讀這個，絕不能碰 Tk。
        self._debug_alive = False

        # ---- 全屏自動模式狀態（必須在 __init__ 就存在 ----
        # _refresh_preview / _pump_ui 會在 _start 之前就被 after() 呼叫，
        # 若延後到 _start 才建立，啟動瞬間就會 AttributeError。
        self._auto_roi = None          # 動態縮小的識別框 (x, y, w, h)
        self._search_since = time.time()   # 開始「找不到條」的時刻
        self._search_warned = False
        self._narrow_misses = 0
        self._attach_frames = 0
        self._attach_bars = 0
        # 「只等 !!」流程：本次拋竿後是否已看到倒計時條（僅用於日誌）
        self._bar_seen_in_hook = False

        self.root.title(self.t("app_title"))
        self.root.minsize(MIN_W, MIN_H)
        self.root.resizable(True, True)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._build_ui()
        self._last_f3 = False
        self._poll_f3()
        self._pump_ui()
        self._refresh_preview()
        # 啟動視窗尺寸 = 「不會擠掉文字的可拉伸最小值」。
        # 先量出內容自然需要的寬高，再據此設定 minsize 與初始 geometry，
        # 讓程式一開就是剛好夠用的大小，使用者仍可自由拉大。
        self.root.after(60, self._init_window_size)

        # 重新啟用擷取排除：工具視窗不會被 PrintWindow/mss 一起擷取，
        # 這樣監控畫面就不會把自己畫進去（避免畫中畫/遞迴）。
        # 代價：OBS/截圖軟體看不到本工具視窗。如需 OBS 可看本視窗，
        # 請自行關閉下方這行（同時接受監控畫面可能出現工具殘影）。
        self.root.after(80, self._apply_capture_exclusion)

        if self.detector.tpl_mask is None:
            self.log(f"❌ {self.detector.error}")
        else:
            self.log(f"✅ 已載入模板 {TEMPLATE_NAME} "
                     f"({self.detector.tpl_mask.shape[1]}x"
                     f"{self.detector.tpl_mask.shape[0]}，"
                     f"{self.detector.tpl_area} 前景像素)")

        self.root.after(200, self._startup_checks)

    def t(self, key, **kwargs):
        """翻譯輔助：依當前語言回傳對應字串，支援簡單 {key} 格式化。"""
        base = LANGUAGES["zh_cn"]
        table = LANGUAGES.get(self._lang, base)
        text = table.get(key)
        if text is None:
            text = base.get(key, key)
        if kwargs:
            try:
                text = text.format(**kwargs)
            except Exception:
                pass
        return text

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        # ---- 根佈局：上方控制項（不擴展，保持完整） / 下方監控畫面（擴展佔剩餘空間）----
        self.root.grid_rowconfigure(0, weight=0)
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

        # ---- 上方容器：控制項（固定高度，垂直緊湊，不擴展）----
        top = tk.Frame(self.root)
        top.grid(row=0, column=0, sticky="ew", padx=2, pady=2)

        # ---- 下方容器：只保留日誌（監控畫面已移至 Debug 窗口）----
        bottom = tk.Frame(self.root)
        bottom.grid(row=1, column=0, sticky="nsew", padx=2, pady=2)
        bottom.grid_rowconfigure(0, weight=1)
        bottom.grid_columnconfigure(0, weight=1)

        # 日誌（填滿剩餘空間，可捲動）
        log_frame = tk.LabelFrame(bottom, text=self.t("log_title"), padx=4, pady=3)
        log_frame.grid(row=0, column=0, sticky="nsew", padx=2, pady=2)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=5,
                                                  state="disabled")
        self.log_text.pack(fill="both", expand=True)

        # 日誌工具列：使用者回報「訊息一直被頂走、來不及看」，
        # 因此提供手動清空，並把最大行數限制住，避免無限膨脹拖慢 UI。
        log_tools = tk.Frame(log_frame)
        log_tools.pack(fill="x", pady=(2, 0))
        tk.Button(log_tools, text=self.t("log_clear"), bg="#455A64", fg="white",
                  font=("Microsoft JhengHei", 8),
                  command=self._clear_log).pack(side="left", padx=1, ipady=1)
        tk.Button(log_tools, text=self.t("log_save"), bg="#00695C", fg="white",
                  font=("Microsoft JhengHei", 8),
                  command=self._save_log).pack(side="left", padx=1, ipady=1)
        self._log_max_lines = 600
        self._log_paused = False
        self.log_pause_btn = tk.Button(
            log_tools, text=self.t("log_pause"), bg="#6D4C41", fg="white",
            font=("Microsoft JhengHei", 8), command=self._toggle_log_pause)
        self.log_pause_btn.pack(side="left", padx=1, ipady=1)

        # 抓幀存檔：使用者回報「一截圖遊戲畫面就消失，沒法給我看」。
        # 這裡直接存「程式手上那一幀原始畫面」＋ 偵測的遮罩，
        # 完全不經過系統截圖，所以不會觸發遊戲的截圖行為。
        tk.Button(log_tools, text=self.t("dump_frame"), bg="#7B1FA2", fg="white",
                  font=("Microsoft JhengHei", 8),
                  command=self._dump_frame).pack(side="left", padx=1, ipady=1)

        # 右側日誌別名（與 log_text 同一個物件，避免 _drain_logs 報錯）
        self.right_log_text = self.log_text

        # ===== 上方控制項（由上到下，極緊湊）=====

        # ---- 第一列：狀態按鈕 + 語言切換（右對齊） ----
        row1 = tk.Frame(top)
        row1.pack(side="top", fill="x", padx=0, pady=(0, 2))

        self.toggle_btn = tk.Button(row1, text=self.t("not_running"), bg="#4CAF50",
                                    fg="white", font=("Microsoft JhengHei", 10, "bold"),
                                    command=self.toggle_bot)
        self.toggle_btn.pack(side="left", padx=(0, 6), pady=(0, 3), ipady=4)

        self._osc_test_btn = tk.Button(row1, text=self.t("osc_test"), bg="#FF9800", fg="white",
                                       font=("Microsoft JhengHei", 9, "bold"),
                                       command=None)
        self._osc_test_btn.pack(side="left", padx=(0, 8), pady=(0, 3), ipady=4)
        self._osc_test_btn.bind("<ButtonPress-1>", self._osc_press)
        self._osc_test_btn.bind("<ButtonRelease-1>", self._osc_release)
        self.root.bind("<ButtonRelease-1>", self._osc_release_any, add="+")

        # 語言切換放在 OSC 測試按鈕同一行後面（使用者指定）
        tk.Label(row1, text=self.t("lang") + ":", font=("Microsoft JhengHei", 8)).pack(side="left", padx=(8, 2))
        self.lang_var = tk.StringVar(
            value=LANG_NAMES.get(self._lang, self._lang))
        self.lang_menu = tk.OptionMenu(row1, self.lang_var,
                                       *LANG_NAMES.values(),
                                       command=self._on_lang_change)
        self.lang_menu.config(font=("Microsoft JhengHei", 8), width=6)
        self.lang_menu.pack(side="left", padx=(0, 2), pady=(0, 3))

        # ---- 參數設定（3列×4行，標籤縮短）----
        param_frame = tk.LabelFrame(top, text=self.t("params"), padx=4, pady=2)
        param_frame.pack(side="top", fill="x", padx=0, pady=(0, 2))

        self.param_vars = {}
        self.param_labels = {}          # 語言切換時要一起更新
        for idx, (key, label, default, typ) in enumerate(PARAM_SPECS):
            row, col = divmod(idx, 3)
            cell = tk.Frame(param_frame)
            cell.grid(row=row, column=col, sticky="w", padx=2, pady=2)
            lbl = tk.Label(cell, text=self.t(key), width=16, anchor="w")
            lbl.pack(side="left")
            self.param_labels[key] = lbl
            var = tk.StringVar(value=str(self.settings.get(key)))
            entry = tk.Entry(cell, textvariable=var, width=5, justify="right")
            entry.pack(side="left", padx=(2, 0))
            self.param_vars[key] = (var, entry)
            var.trace_add("write",
                          lambda *_a, k=key, t=typ, e=entry: self._on_param(k, t, e))

        for col in range(3):
            param_frame.grid_columnconfigure(col, weight=1)

        # 「修改馬上生效」提示（使用者要求放在參數設定下面）
        self.params_hint = tk.Label(
            param_frame, text=self.t("params_hint"),
            anchor="w", fg="#2E7D32", font=("Microsoft JhengHei", 7))
        self.params_hint.grid(row=(len(PARAM_SPECS) + 2) // 3, column=0,
                              columnspan=3, sticky="w", padx=2, pady=(1, 0))

        # ---- 快速操作按鈕第一行：框選 / 清除框選 ----
        ctrl_row1 = tk.Frame(top)
        ctrl_row1.pack(side="top", fill="x", padx=0, pady=2)

        self.select_roi_btn = tk.Button(ctrl_row1, text=self.t("select_roi"), bg="#2196F3", fg="white",
                  font=("Microsoft JhengHei", 8),
                  command=self.select_roi)
        self.select_roi_btn.pack(side="left", padx=1, ipady=2)

        self.clear_roi_btn = tk.Button(ctrl_row1, text=self.t("clear_roi"), bg="#F44336", fg="white",
                  font=("Microsoft JhengHei", 8),
                  command=self.clear_roi)
        self.clear_roi_btn.pack(side="left", padx=1, ipady=2)

        # ---- 快速操作按鈕第二行 ----
        # 順序（使用者指定）：恢復預設參數 → 導出參數 → 導入參數
        #                    → 預設窗口大小 → Debug 窗口 → 語言
        ctrl_row2 = tk.Frame(top)
        ctrl_row2.pack(side="top", fill="x", padx=0, pady=2)

        self.restore_default_params_btn = tk.Button(ctrl_row2, text=self.t("restore_default_params"), bg="#795548", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._restore_default_params)
        self.restore_default_params_btn.pack(side="left", padx=1, ipady=2)

        # 參數剪貼板：方便把自己的調校結果貼給別人 / 貼回來
        self.param_export_btn = tk.Button(ctrl_row2, text=self.t("param_export"), bg="#00897B", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._export_params_clipboard)
        self.param_export_btn.pack(side="left", padx=1, ipady=2)

        self.param_import_btn = tk.Button(ctrl_row2, text=self.t("param_import"), bg="#5C6BC0", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._import_params_clipboard)
        self.param_import_btn.pack(side="left", padx=1, ipady=2)

        self.default_size_btn = tk.Button(ctrl_row2, text=self.t("default_window_size"), bg="#607D8B", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._reset_window_size)
        self.default_size_btn.pack(side="left", padx=1, ipady=2)

        self.debug_window_btn = tk.Button(ctrl_row2, text=self.t("debug_window"), bg="#9C27B0", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._toggle_debug_window)
        self.debug_window_btn.pack(side="left", padx=1, ipady=2)

        # ---- 識別區域模式（單行互斥雙選）----
        mode_frame = tk.LabelFrame(top, text=self.t("mode"), padx=3, pady=1)
        mode_frame.pack(side="top", fill="x", padx=0, pady=(2, 1))
        self.mode_var = tk.StringVar(value=self.settings.get_mode())
        tk.Radiobutton(
            mode_frame, text=self.t("mode_auto"), variable=self.mode_var,
            value="auto", anchor="w", command=self._on_mode_change).pack(side="left", padx=(2, 6))
        tk.Radiobutton(
            mode_frame, text=self.t("mode_manual"), variable=self.mode_var,
            value="manual", anchor="w", command=self._on_mode_change).pack(side="left", padx=(0, 2))

        # 模式說明小字（依目前模式顯示對應提示：手動模式強調「框越小越流暢」）
        _hint_key = ("mode_hint_auto" if self.mode_var.get() == "auto"
                     else "mode_hint_manual")
        self.mode_hint = tk.Label(
            top, text=self.t(_hint_key),
            anchor="w", fg="#666", font=("Microsoft JhengHei", 7))
        self.mode_hint.pack(side="top", fill="x", padx=3, pady=(0, 1))

        # ---- 自訓練開關 + 訓練結果導出／導入（同一行）----
        # 使用者要求「工具能自行改善識別率」：勾選後會依實際命中情況
        # 自動微調匹配門檻，適應當下天氣／濾鏡。
        # 訓練結果可導出成 JSON 分給別人，也能導入別人（或自己上次）的成果。
        train_row = tk.Frame(top)
        train_row.pack(side="top", fill="x", padx=0, pady=(0, 1))

        self.train_var = tk.BooleanVar(value=self.settings.get_self_train())
        self.train_chk = tk.Checkbutton(
            train_row, text=self.t("self_train"), variable=self.train_var,
            command=self._on_self_train, anchor="w",
            font=("Microsoft JhengHei", 8))
        self.train_chk.pack(side="left", padx=(0, 4))

        self.train_export_btn = tk.Button(train_row, text=self.t("train_export"), bg="#6A1B9A", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._export_training_data)
        self.train_export_btn.pack(side="left", padx=1, ipady=1)

        self.train_import_btn = tk.Button(train_row, text=self.t("train_import"), bg="#4527A0", fg="white",
                   font=("Microsoft JhengHei", 8),
                   command=self._import_training_data)
        self.train_import_btn.pack(side="left", padx=1, ipady=1)

        # ---- 操作模式（OSC / 模擬左鍵），預設 OSC ----
        tk.Label(train_row, text=self.t("input_mode") + ":",
                 font=("Microsoft JhengHei", 8)).pack(side="left", padx=(10, 2))
        self.input_var = tk.StringVar(value=self.settings.get_input_mode())
        self.input_osc_radio = tk.Radiobutton(
            train_row, text=self.t("input_mode_osc"), variable=self.input_var,
            value="osc", command=self._on_input_mode_change,
            font=("Microsoft JhengHei", 8))
        self.input_osc_radio.pack(side="left", padx=(0, 2))
        self.input_mouse_radio = tk.Radiobutton(
            train_row, text=self.t("input_mode_mouse"), variable=self.input_var,
            value="mouse", command=self._on_input_mode_change,
            font=("Microsoft JhengHei", 8))
        self.input_mouse_radio.pack(side="left", padx=(0, 2))

        self.input_hint = tk.Label(
            top, text=self.t("input_mode_hint_auto" if self.input_var.get() == "osc"
                             else "input_mode_hint_mouse"),
            anchor="w", fg="#666", font=("Microsoft JhengHei", 7))
        self.input_hint.pack(side="top", fill="x", padx=4, pady=(0, 1))

        # ---- 偵測流程（兩套互斥，兩選項各佔一行並附說明）----
        # 使用者要求：倒計時條流程 / 只等 !! 流程，二選一、改動立即生效。
        flow_frame = tk.LabelFrame(top, text=self.t("flow"), padx=4, pady=1)
        flow_frame.pack(side="top", fill="x", padx=0, pady=(1, 1))
        self.flow_var = tk.StringVar(value=self.settings.get_detect_flow())
        self.flow_bar_radio = tk.Radiobutton(
            flow_frame, text=self.t("flow_bar"), variable=self.flow_var,
            value="bar", anchor="w", command=self._on_flow_change,
            font=("Microsoft JhengHei", 8))
        self.flow_bar_radio.pack(side="top", fill="x")
        self.flow_bar_desc = tk.Label(
            flow_frame, text=self.t("flow_bar_desc"), anchor="w",
            fg="#666", justify="left", wraplength=880,
            font=("Microsoft JhengHei", 7))
        self.flow_bar_desc.pack(side="top", fill="x", padx=(20, 0))

        self.flow_glyph_radio = tk.Radiobutton(
            flow_frame, text=self.t("flow_glyph"), variable=self.flow_var,
            value="glyph", anchor="w", command=self._on_flow_change,
            font=("Microsoft JhengHei", 8))
        self.flow_glyph_radio.pack(side="top", fill="x")
        self.flow_glyph_desc = tk.Label(
            flow_frame, text=self.t("flow_glyph_desc"), anchor="w",
            fg="#666", justify="left", wraplength=880,
            font=("Microsoft JhengHei", 7))
        self.flow_glyph_desc.pack(side="top", fill="x", padx=(20, 0))

        self.flow_note = tk.Label(
            flow_frame, text=self.t("flow_note"), anchor="w",
            fg="#8D6E63", font=("Microsoft JhengHei", 7))
        self.flow_note.pack(side="top", fill="x", pady=(1, 0))

        # ---- 擷取來源：只保留螢幕擷取（mss）----
        # 實測結論（皆為本機真實 VRChat，非合成資料）：
        #   PrintWindow：VRChat（Unity/D3D11）一律回傳空白
        #                （mean=0.00 std=0.00 uniq=1，見 _vrchat_probe.py），
        #                這是引擎限制，不是參數問題。
        #   WGC        ：windows-capture 1.4.4 在本機會 native crash
        #                （"Rust cannot catch foreign exceptions"），
        #                主行程與獨立子行程皆同，對記事本也失敗。
        # 既然只有 mss 可用，就不該再讓使用者選一個必然失敗的選項。
        tk.Label(top, text="🖥️ 擷取方式：螢幕擷取（mss）",
                 anchor="w", fg="#2E7D32",
                 font=("Microsoft JhengHei", 8)).pack(
            side="top", fill="x", padx=4, pady=(0, 1))

        # ---- ROI 狀態（單行小字）----
        info = tk.Frame(top)
        info.pack(side="top", fill="x", padx=0, pady=(1, 0))
        self.roi_label = tk.Label(info, text=self.t("roi_status"),
                                  anchor="w", fg="#555", font=("Microsoft JhengHei", 8))
        self.roi_label.pack(side="left")

        rois = self.settings.get_roi()
        if rois[0]:
            self._show_roi(rois[0])

        # 識別失敗時的建議（使用者要求：GUI 中提示可換位置／換場景）
        self.identify_tip = tk.Label(
            top, text=self.t("identify_tip"), anchor="w",
            fg="#8D6E63", font=("Microsoft JhengHei", 7))
        self.identify_tip.pack(side="top", fill="x", padx=4, pady=(1, 0))
        # 依目前流程把用不到的參數名變灰
        self._update_param_grayout()

    def _show_roi(self, roi):
        x, y, w, h = roi
        self.roi_label.config(text=self.t("roi_custom").format(x=x, y=y, w=w, h=h))

    def _apply_capture_source(self):
        """把擷取來源固定為 mss（唯一實測可用者）。

        PrintWindow 對 VRChat 一律空白、WGC 在本機會 native crash，
        因此不再提供切換；這個方法保留是為了把舊 config 裡的
        "printwindow" 自動遷移成 "screen"，避免沿用失效設定。
        """
        try:
            saved, _ = self.settings.get_capture_source()
        except Exception:
            saved = None
        if saved != "screen":
            self.settings.set_capture_source("screen")
            self._schedule_save()
        self.source.set_capture_source("screen")

    def _on_lang_change(self, value=None):
        """語言切換：立即重新整理所有 UI 文字。"""
        disp = value if value is not None else self.lang_var.get()
        new_lang = LANG_BY_NAME.get(disp, disp)
        if new_lang not in LANGUAGES:
            new_lang = "zh_cn"
        self._lang = new_lang
        self.lang_var.set(LANG_NAMES.get(new_lang, new_lang))
        self.settings.set("lang", new_lang)
        self._schedule_save()
        # 重新設定視窗標題
        self.root.title(self.t("app_title"))
        # 重新整理各控制項文字
        self.toggle_btn.config(text=self.t("running" if self.is_running else "not_running"))
        _hint_key = ("mode_hint_auto" if self.mode_var.get() == "auto"
                     else "mode_hint_manual")
        self.mode_hint.config(text=self.t(_hint_key))
        if hasattr(self, "select_roi_btn"):
            self.select_roi_btn.config(text=self.t("select_roi"))
        if hasattr(self, "clear_roi_btn"):
            self.clear_roi_btn.config(text=self.t("clear_roi"))
        if hasattr(self, "default_size_btn"):
            self.default_size_btn.config(text=self.t("default_window_size"))
        if hasattr(self, "debug_window_btn"):
            self.debug_window_btn.config(text=self.t("debug_window"))
        if hasattr(self, "train_chk"):
            self.train_chk.config(text=self.t("self_train"))
        if hasattr(self, "param_export_btn"):
            self.param_export_btn.config(text=self.t("param_export"))
        if hasattr(self, "param_import_btn"):
            self.param_import_btn.config(text=self.t("param_import"))
        if hasattr(self, "train_export_btn"):
            self.train_export_btn.config(text=self.t("train_export"))
        if hasattr(self, "train_import_btn"):
            self.train_import_btn.config(text=self.t("train_import"))
        if hasattr(self, "input_osc_radio"):
            self.input_osc_radio.config(text=self.t("input_mode_osc"))
        if hasattr(self, "input_mouse_radio"):
            self.input_mouse_radio.config(text=self.t("input_mode_mouse"))
        if hasattr(self, "input_hint"):
            self.input_hint.config(
                text=self.t("input_mode_hint_auto"
                            if self.input_var.get() == "osc"
                            else "input_mode_hint_mouse"))
        if hasattr(self, "params_hint"):
            self.params_hint.config(text=self.t("params_hint"))
        if hasattr(self, "identify_tip"):
            self.identify_tip.config(text=self.t("identify_tip"))
        if hasattr(self, "flow_bar_radio"):
            self.flow_bar_radio.config(text=self.t("flow_bar"))
        if hasattr(self, "flow_glyph_radio"):
            self.flow_glyph_radio.config(text=self.t("flow_glyph"))
        if hasattr(self, "flow_bar_desc"):
            self.flow_bar_desc.config(text=self.t("flow_bar_desc"))
        if hasattr(self, "flow_glyph_desc"):
            self.flow_glyph_desc.config(text=self.t("flow_glyph_desc"))
        if hasattr(self, "flow_note"):
            self.flow_note.config(text=self.t("flow_note"))
        self._update_param_grayout()
        # 參數標籤本身也要跟著語言切換
        for key, lbl in getattr(self, "param_labels", {}).items():
            try:
                lbl.config(text=self.t(key))
            except Exception:
                pass
        if hasattr(self, "restore_default_params_btn"):
            self.restore_default_params_btn.config(text=self.t("restore_default_params"))
        if hasattr(self, "_osc_test_btn"):
            self._osc_test_btn.config(text=self.t("osc_test"))
        # 參數標籤與 ROI 狀態
        for key, (var, entry) in self.param_vars.items():
            # 參數標籤：直接把 cell 裡第一個 Label 更新
            cell = entry.master
            for w in cell.winfo_children():
                if isinstance(w, tk.Label):
                    w.config(text=self.t(key))
                    break
        roi, _ = self.settings.get_roi()
        if self.mode_var.get() == "auto":
            self.roi_label.config(text=self.t("roi_auto"))
        elif roi:
            self._show_roi(roi)
        else:
            self.roi_label.config(text=self.t("roi_manual_none"))
        self.log("🌐 已切換語言：" + self._lang)

    def _on_mode_change(self):
        """識別模式切換：全屏自動 / 手動框選，兩者互斥。"""
        mode = self.mode_var.get()
        self.settings.set_mode(mode)
        self._schedule_save()
        # 提示文字隨模式更新（手動模式強調「框越小越流暢」）
        _hint_key = ("mode_hint_auto" if mode == "auto" else "mode_hint_manual")
        self.mode_hint.config(text=self.t(_hint_key))
        if mode == "auto":
            self.roi_label.config(text=self.t("roi_auto"))
            self.log(self.t("log_mode_auto"))
        else:
            roi, _ = self.settings.get_roi()
            if roi:
                self._show_roi(roi)
                self.log(self.t("log_mode_manual_set"))
            else:
                self.roi_label.config(text=self.t("roi_manual_none"))
                self.log(self.t("log_mode_manual_none"))

    def _restore_default_params(self):
        """將所有參數恢復為出廠預設值。"""
        for key, (_var, entry) in self.param_vars.items():
            default = DEFAULT_PARAMS[key]
            self.settings.set(key, default)
            _var.set(str(default))
            entry.config(bg="white")
        # 立即同步匹配門檻到偵測器
        self.detector.match_threshold = float(DEFAULT_PARAMS["match_threshold"])
        self._schedule_save()
        self.log(self.t("params_restored"))

    # ---------------------------------------------------- 參數剪貼板
    def _export_params_clipboard(self):
        """把目前所有參數以簡短文字格式複製到剪貼板。

        格式刻意做成「一行一個 key=value」，方便貼到聊天室或論壇，
        也方便使用者自己手改後再貼回來。
        """
        try:
            lines = ["# VRChat AutoFish params v%s" % VERSION]
            for key, _label, _default, _typ in PARAM_SPECS:
                lines.append("%s=%s" % (key, self.settings.get(key)))
            text = "\n".join(lines)
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
            self.log(self.t("param_export_done"))
        except Exception as exc:
            self.log("❌ 導出參數失敗：%s" % exc)

    def _import_params_clipboard(self):
        """從剪貼板讀取參數並套用。

        容錯設計：
          - 忽略空行與 # 註解
          - 接受 key=value、key: value、"key": "value" 等寫法
          - 未知的 key 直接忽略（不報錯，方便跨版本貼）
          - 數值不合法或 <= 0 的項目跳過並保留原值
          - 若一個有效項目都沒有，則完全不變更
        """
        try:
            raw = self.root.clipboard_get()
        except Exception:
            self.log(self.t("param_import_empty"))
            return
        if not raw or not raw.strip():
            self.log(self.t("param_import_empty"))
            return

        valid = {k: t for k, _l, _d, t in PARAM_SPECS}
        applied = 0
        for line in raw.splitlines():
            line = line.strip().strip(",")
            if not line or line.startswith("#"):
                continue
            # 去掉可能的 JSON 標點與引號
            line = line.strip("{}[]").strip()
            for sep in ("=", ":"):
                if sep in line:
                    key, _, value = line.partition(sep)
                    break
            else:
                continue
            key = key.strip().strip("\"'").strip()
            value = value.strip().strip("\"'").strip().rstrip(",")
            if key not in valid:
                continue
            typ = valid[key]
            try:
                num = typ(value)
            except (TypeError, ValueError):
                continue
            if num <= 0:
                continue
            if key in ("confirm_frames", "max_retry"):
                num = int(num)
            self.settings.set(key, num)
            applied += 1

        if applied == 0:
            self.log(self.t("param_import_fail"))
            return

        # 把值回填到輸入框，並同步偵測器
        for key, (_var, entry) in self.param_vars.items():
            _var.set(str(self.settings.get(key)))
            entry.config(bg="white")
        self.detector.match_threshold = float(
            self.settings.get("match_threshold"))
        self._schedule_save()
        self.log(self.t("param_import_done") + " (%d 項)" % applied)

    def _export_training_data(self):
        """把自訓練的學習成果寫成 JSON，讓使用者能回報給開發者改進。

        為什麼需要這個：
          自訓練的分數（命中群 / 未命中群）原本只存在記憶體裡，
          關掉程式就全部消失。使用者想「把訓練過的結果交給我」時，
          沒有任何檔案可以拿出來。這裡把它落地成可讀的 JSON。

        內容設計原則：只放「能改進識別」的資訊，不含任何畫面截圖或
        個人資料（隱私優先）。包含：
          - 學習到的門檻 vs 使用者原設定門檻
          - 命中 / 未命中的分數分佈（百分位）
          - 兩群是否分得開（間隙）——這是判斷「該不該調門檻」的依據
          - 執行環境（版本、DPI、解析度）讓數字可重現
        """
        det = self.detector
        try:
            hits = [float(v) for v in getattr(det, "_hit_scores", [])]
            misses = [float(v) for v in getattr(det, "_miss_scores", [])]
        except Exception:
            hits, misses = [], []
        if not hits and not misses:
            self.log(self.t("train_export_empty"))
            return

        def _pct(vals):
            if not vals:
                return None
            arr = np.asarray(vals, dtype=np.float64)
            return {
                "n": int(arr.size),
                "min": round(float(arr.min()), 4),
                "p10": round(float(np.percentile(arr, 10)), 4),
                "median": round(float(np.percentile(arr, 50)), 4),
                "p90": round(float(np.percentile(arr, 90)), 4),
                "max": round(float(arr.max()), 4),
                "mean": round(float(arr.mean()), 4),
                "std": round(float(arr.std()), 4),
            }

        base_thr = float(self.settings.get("match_threshold"))
        learned = float(getattr(det, "_learned_threshold", base_thr))
        gap = None
        separable = None
        if hits and misses:
            hit_lo = float(np.percentile(hits, 10))
            miss_hi = float(np.percentile(misses, 90))
            gap = round(hit_lo - miss_hi, 4)
            separable = bool(hit_lo > miss_hi + 0.05)

        try:
            shape = self.source.frame_shape()
        except Exception:
            shape = None

        payload = {
            "schema": "autofish_training_dump/v1",
            "app_version": VERSION,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "adaptive_on": bool(getattr(det, "_adaptive_on", False)),
            "thresholds": {
                "user_setting": round(base_thr, 4),
                "learned": round(learned, 4),
                "delta": round(learned - base_thr, 4),
            },
            "hit_scores": _pct(hits),
            "miss_scores": _pct(misses),
            "separation": {
                "gap_p10_hit_minus_p90_miss": gap,
                "separable": separable,
                "note": "gap > 0 且 separable=true 才代表門檻有明確最佳位置",
            },
            "capture": {
                "source": "screen(mss)",
                "frame_w": int(shape[0]) if shape else None,
                "frame_h": int(shape[1]) if shape else None,
                "dpi_aware": True,
            },
            "detector": {
                "template": os.path.basename(getattr(det, "template_path", "") or ""),
                "confirm_frames": int(self.settings.get("confirm_frames")),
            },
        }

        path = os.path.join(
            _app_dir(), "training_dump_%s.json" % time.strftime("%Y%m%d_%H%M%S"))
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log(f"❌ 導出訓練結果失敗：{e}")
            return
        self.log(self.t("train_export_ok").format(path=path))
        # 順便把內容複製到剪貼板，使用者可以直接貼給我
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(
                json.dumps(payload, ensure_ascii=False, indent=2))
        except Exception:
            pass

    def _on_self_train(self):
        """自訓練開關（可選，預設關閉）。"""
        if not hasattr(self, "train_var"):
            return
        on = bool(self.train_var.get())
        self.settings.set_self_train(on)
        self.detector._adaptive_on = on
        if not on:
            # 關閉時回到使用者設定的固定門檻，但「保留」已學樣本，
            # 下次再開啟或匯出時仍然拿得到（使用者要求可保存）。
            self.detector._learned_threshold = float(
                self.settings.get("match_threshold"))
        self.settings.set_train_data(self.detector.export_samples())
        self._schedule_save()
        self.log("🧠 已開啟「自訓練」：會依實際命中情況自動微調門檻。"
                 if on else "🧠 已關閉「自訓練」：使用固定門檻。")

    # ---------------------------------------------------- 操作模式 / 流程
    def _on_input_mode_change(self):
        """OSC / 模擬左鍵切換：立即生效並持久化。"""
        mode = self.input_var.get()
        self.settings.set_input_mode(mode)
        self._schedule_save()
        if hasattr(self, "input_hint"):
            self.input_hint.config(
                text=self.t("input_mode_hint_auto" if mode == "osc"
                            else "input_mode_hint_mouse"))
        self.log(self.t("log_input_mode_osc" if mode == "osc"
                        else "log_input_mode_mouse"))

    def _on_flow_change(self):
        """倒計時條流程 / 只等 !! 流程切換：立即生效並更新參數灰顯。"""
        flow = self.flow_var.get()
        self.settings.set_detect_flow(flow)
        self._schedule_save()
        self._update_param_grayout()
        self.log(self.t("flow_bar_desc") if flow == "bar"
                 else self.t("flow_glyph_desc"))

    def _update_param_grayout(self):
        """依目前流程把用不到的參數名稱變灰（只灰名稱，不禁用輸入框）。"""
        flow = self.flow_var.get() if hasattr(self, "flow_var") else "bar"
        # bar 流程需要倒計時條相關參數；glyph 流程不需要「等條」的參數
        gray = set()
        if flow == "glyph":
            gray = {"lost_grace", "confirm_frames", "search_timeout"}
        for key, lbl in getattr(self, "param_labels", {}).items():
            try:
                lbl.config(fg="#AAAAAA" if key in gray else "#000000")
            except Exception:
                pass

    # ---------------------------------------------------- 訓練結果導入
    def _import_training_data(self):
        """從剪貼板導入他人（或自己上次）的訓練結果，立即套用到偵測器。"""
        try:
            raw = self.root.clipboard_get()
        except Exception:
            self.log(self.t("train_import_empty"))
            return
        if not raw or not raw.strip():
            self.log(self.t("train_import_empty"))
            return
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            self.log(self.t("train_import_fail"))
            return
        if not isinstance(data, dict) or "schema" not in str(data.get("schema", "")):
            # 兼容簡化格式：直接給 hits/misses/threshold
            if not isinstance(data, dict) or not (
                    data.get("hits") or data.get("misses")):
                self.log(self.t("train_import_fail"))
                return
        ver = str(data.get("app_version") or data.get("version") or "?")
        try:
            hits, misses = self.detector.import_samples(data)
        except ValueError:
            self.log(self.t("train_import_fail"))
            return
        thr = float(self.detector.effective_threshold)
        # 使用者要求：自訓練開關由使用者自己決定，工具不得自行切換。
        self.settings.set_train_data(self.detector.export_samples())
        self._schedule_save()
        if ver not in ("?", VERSION):
            self.log(self.t("train_import_badver").format(ver=ver, cur=VERSION))
        self.log(self.t("train_import_ok").format(
            hits=hits, misses=misses, thr=thr))

    def _debug_open(self):
        """Debug 獨立窗口是否開啟。"""
        return self._debug_win is not None and self._debug_win.winfo_exists()

    def _toggle_debug_window(self):
        """開啟/關閉 Debug 獨立監控窗口。

        整個監控畫面功能（擷取畫面、識別區域框線、即時幀顯示）都重寫到這裡。
        主視窗只保留控制項與日誌，不再內建監控畫面。
        """
        if self._debug_open():
            self._close_debug_window()
            return

        self._debug_win = tk.Toplevel(self.root)
        self._debug_win.title(self.t("debug_window"))
        self._debug_win.geometry("960x540")
        self._debug_win.resizable(True, True)
        # 關閉 X 按鈕時也走關閉流程
        self._debug_win.protocol("WM_DELETE_WINDOW", self._close_debug_window)

        # Debug 窗口是獨立 HWND，必須單獨排除擷取，否則它會拍到自己的畫面，
        # 造成無限嵌套（畫面裡有畫面裡有畫面…）。
        try:
            self._debug_win.update_idletasks()
            enable_capture_exclusion(int(self._debug_win.winfo_id()))
        except Exception:
            pass

        # 旗標要在窗口真正可用後才設 True，worker thread 據此推幀。
        self._debug_alive = True

        frame = tk.Frame(self._debug_win, bg="#1a1a1a")
        frame.pack(fill="both", expand=True, padx=2, pady=2)

        self._debug_canvas = tk.Canvas(frame, bg="#1a1a1a", highlightthickness=0)
        self._debug_canvas.pack(fill="both", expand=True)
        self._debug_canvas.bind("<Configure>", lambda _e: None)  # 預留重繪鉤子

        # 初始提示文字
        self._debug_photo = None
        try:
            self._debug_canvas.create_text(
                480, 270,
                text=self.t("waiting"), fill="#666",
                font=("Microsoft JhengHei", 12), anchor="center")
        except Exception:
            pass

        self.log("🪟 Debug 窗口已開啟：即時顯示 VRChat 擷取畫面。")

        # 啟動 Debug 窗口幀輪詢
        self._debug_after_id = self.root.after(30, self._pump_debug)

    def _close_debug_window(self):
        """關閉 Debug 獨立窗口，停止該窗口的幀輪詢。"""
        try:
            if self._debug_after_id is not None:
                self.root.after_cancel(self._debug_after_id)
                self._debug_after_id = None
        except Exception:
            pass
        # 先關旗標，讓 worker thread 立刻停止推幀，再銷毀窗口。
        self._debug_alive = False
        if self._debug_win is not None:
            try:
                self._debug_win.destroy()
            except Exception:
                pass
        self._debug_win = None
        self._debug_canvas = None
        self._debug_photo = None

    def _pump_debug(self):
        """Debug 窗口的幀渲染：從 _ui_queue 取幀，顯示在 _debug_canvas 上。

        若 Debug 窗口已關閉，則不再排程下一次輪詢。
        """
        if not self._debug_alive or self._debug_canvas is None:
            return
        latest = None
        try:
            while True:
                latest = self._ui_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            if latest is not None:
                img = latest
                h, w = img.shape[:2]
                cw = max(80, self._debug_canvas.winfo_width())
                ch = max(80, self._debug_canvas.winfo_height())
                scale = min(cw / w, ch / h)
                scale = min(scale, 1.0)  # Debug 窗口可顯示完整比例
                nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
                if (nw, nh) != (w, h):
                    img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
                photo = ImageTk.PhotoImage(Image.fromarray(rgb))
                self._debug_photo = photo  # 保持引用，避免被 GC
                self._debug_canvas.delete("all")
                self._debug_canvas.create_image(
                    cw // 2, ch // 2, image=photo, anchor="center")
                # 左上角疊加幀率（使用者要求：debug 視窗要看得到 FPS）
                off_x = (cw - nw) // 2
                off_y = (ch - nh) // 2
                fps = float(getattr(self, "_fps_value", 0.0))
                try:
                    self._debug_canvas.create_text(
                        off_x + 8, off_y + 8,
                        text=f"{fps:.1f} FPS",
                        fill="#00FF88", anchor="nw",
                        font=("Consolas", 11, "bold"))
                except Exception:
                    pass
            else:
                # 沒有幀時：若 Debug 窗口剛開啟還未顯示過畫面，顯示提示文字
                if self._debug_photo is None:
                    self._debug_canvas.delete("all")
                    cw = max(80, self._debug_canvas.winfo_width())
                    ch = max(80, self._debug_canvas.winfo_height())
                    self._debug_canvas.create_text(
                        cw // 2, ch // 2,
                        text=self.t("no_screen"),
                        fill="#666", font=("Microsoft JhengHei", 9), anchor="center")
        except Exception:
            pass
        # 若 Debug 窗口仍開啟，繼續輪詢
        if self._debug_alive and self._debug_canvas is not None:
            self._debug_after_id = self.root.after(30, self._pump_debug)

    def _content_min_size(self):
        """量出「不會擠掉任何文字」的最小可拉伸寬高。

        作法：對根視窗的每個 grid 子元件取自然需求尺寸，寬取最大值、
        高取總和（日誌區是唯一可壓縮的部分，因此不再額外放大）。
        這樣得到的值就是內容的硬性下限。
        """
        self.root.update_idletasks()
        need_w, need_h = 0, 0
        for child in self.root.grid_slaves():
            info = child.grid_info()
            need_w = max(need_w, child.winfo_reqwidth())
            need_h += child.winfo_reqheight()
            # 併入 grid 自身的 padx / pady 留白
            try:
                need_w += int(info.get("padx", 0)) * 2
                need_h += int(info.get("pady", 0)) * 2
            except Exception:
                pass
        # 視窗邊框與內部留白
        return max(MIN_W, need_w + 16), max(MIN_H, need_h + 24)

    def _init_window_size(self):
        """啟動時把視窗設成內容最小尺寸，並置中到螢幕。"""
        try:
            w, h = self._content_min_size()
            self.root.minsize(int(w), int(h))
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            # 不超出可用螢幕
            w = min(int(w), sw - 40)
            h = min(int(h), sh - 80)
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 3)
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            self.root.geometry(f"{WIN_W}x{WIN_H}")

    def _reset_window_size(self):
        """恢復預設視窗大小（= 內容最小尺寸）。"""
        try:
            w, h = self._content_min_size()
            self.root.minsize(int(w), int(h))
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            w = min(int(w), sw - 40)
            h = min(int(h), sh - 80)
            x = max(0, (sw - w) // 2)
            y = max(0, (sh - h) // 3)
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        except Exception:
            pass
        self.log("🪟 視窗已恢復預設大小。")

    def _apply_min_size(self):
        """依「實際內容需要的尺寸」計算最小視窗大小。

        使用者要求：視窗可自由調整大小，但文字不能被擠掉。
        監控畫面已獨立到 Debug 窗口，因此這裡只依控制項 + 日誌的
        自然需求尺寸計算，不預留監控區。
        """
        try:
            w, h = self._content_min_size()
            self.root.minsize(int(w), int(h))
        except Exception:
            self.root.minsize(MIN_W, MIN_H)

    def _on_param(self, key, typ, entry):
        var = self.param_vars[key][0]
        raw = var.get().strip()
        try:
            value = typ(raw)
            # 拋竿蓄力允許 0（立刻拋竿）；其他參數仍必須 > 0
            if value < 0 or (value == 0 and key != "cast_hold"):
                raise ValueError
        except ValueError:
            entry.config(bg="#FFCDD2")            # 紅底提示格式錯誤
            return
        entry.config(bg="white")
        self.settings.set(key, value)             # 立即生效（worker 每幀取快照）
        if key == "match_threshold":
            self.detector.match_threshold = value
        elif key == "desat_sens":
            Detector.desat_sens = max(0.30, min(1.0, float(value)))
        elif key == "slant_tol":
            Detector.slant_tol = max(1.0, min(3.0, float(value)))
        self._schedule_save()

    def _schedule_save(self):
        """打字時不要每個字都寫檔，停止輸入 0.6 秒後才存。"""
        if not hasattr(self, "_save_job") or self.root is None:
            return
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
        self._save_job = self.root.after(600, self._flush_save)

    def _flush_save(self):
        self._save_job = None
        self.settings.save()

    # ------------------------------------------------------------ 日誌
    def log(self, message):
        # 防禦：__init__ 最早期（或例外處理路徑）就可能呼叫到這裡。
        # 屬性順序在 1.9.2 修過一次，這裡再加一層保險，避免「日誌」這種
        # 附屬功能把整個程式拖垮。
        q = getattr(self, "_log_queue", None)
        if q is None:
            return
        self._latest_log_line = message
        try:
            q.put(message)
        except Exception:
            pass

    def _drain_logs(self):
        """把佇列裡的日誌寫進文字框。

        使用者回報「訊息一直發送、其他內容很快被頂走來不及看」，因此：
          • 支援暫停（暫停時仍收進佇列，恢復後一次補上）
          • 限制最大行數，超過就砍掉最舊的，避免無限累積拖慢 UI
          • 可清空 / 存檔
        """
        if getattr(self, "_log_paused", False):
            return
        try:
            pending = []
            while True:
                try:
                    pending.append(self._log_queue.get_nowait())
                except queue.Empty:
                    break
            if not pending:
                return
            stamp = time.strftime("[%H:%M:%S] ")
            blob = "".join(f"{stamp}{m}\n" for m in pending)
            txt = self.log_text
            txt.config(state="normal")
            txt.insert("end", blob)
            # 行數上限：超過就從頭砍掉多餘的行
            try:
                total = int(txt.index("end-1c").split(".")[0])
                over = total - self._log_max_lines
                if over > 0:
                    txt.delete("1.0", f"{over}.0")
            except Exception:
                pass
            txt.see("end")
            txt.config(state="disabled")
            try:
                print(blob, end="")
            except Exception:
                pass
        except queue.Empty:
            pass

    def _clear_log(self):
        txt = self.log_text
        txt.config(state="normal")
        txt.delete("1.0", "end")
        txt.config(state="disabled")

    def _save_log(self):
        """把目前日誌存成文字檔，方便回報問題或事後比對。"""
        try:
            default = "autofish_log_%s.txt" % time.strftime("%Y%m%d_%H%M%S")
            path = filedialog.asksaveasfilename(
                title=self.t("log_save"), defaultextension=".txt",
                initialfile=default,
                filetypes=[("Text", "*.txt"), ("All files", "*.*")])
            if not path:
                return
            content = self.log_text.get("1.0", "end-1c")
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            self.log(f"💾 日誌已存到：{path}")
        except Exception as e:
            messagebox.showerror(self.t("log_save"), str(e))

    def _toggle_log_pause(self):
        """暫停 / 恢復日誌顯示。暫停期間訊息仍進佇列，恢復後補上。"""
        self._log_paused = not getattr(self, "_log_paused", False)
        key = "log_resume" if self._log_paused else "log_pause"
        try:
            self.log_pause_btn.config(text=self.t(key),
                                      bg="#2E7D32" if self._log_paused else "#6D4C41")
        except Exception:
            pass

    def _dump_frame(self):
        """把目前這一幀原始畫面 + 偵測遮罩存成 PNG，供事後除錯。

        使用者回報：遇到極光／特殊天氣濾鏡時倒計時條辨識不到，
        但「一按系統截圖，遊戲畫面就消失」，無法提供證據。
        這裡直接寫出程式自己抓到的那一幀，完全不碰系統截圖，
        所以不會觸發遊戲的截圖偵測行為。
        """
        try:
            frame, src = self.source.full_frame(require_clear=False)
            if frame is None:
                self.log("❌ 目前沒有可用畫面可存（擷取失敗）。")
                return
            stamp = time.strftime("%Y%m%d_%H%M%S")
            outdir = os.path.join(_app_dir(), "debug_shots")
            os.makedirs(outdir, exist_ok=True)
            base = os.path.join(outdir, f"frame_{stamp}")

            cv2.imwrite(base + ".png", frame)

            # 一併存下偵測結果與遮罩，方便比對「為什麼沒認出來」
            det = self.detector.analyze(frame, want_masks=True)
            if det.blue_mask is not None:
                cv2.imwrite(base + "_blue.png", det.blue_mask)
            if det.warm_mask is not None:
                cv2.imwrite(base + "_warm.png", det.warm_mask)

            info = [
                f"source={src}",
                f"shape={frame.shape}",
                f"bar={det.bar}",
                f"glyph_box={det.glyph_box}",
                f"score={det.score:.4f}",
                f"state={getattr(self, '_state', '?')}",
                f"mode={self.mode_var.get() if hasattr(self, 'mode_var') else '?'}",
                f"time={time.strftime('%Y-%m-%d %H:%M:%S')}",
            ]
            with open(base + ".txt", "w", encoding="utf-8") as f:
                f.write("\n".join(info) + "\n")

            self.log(f"📸 已存檔：{base}.png（+ 遮罩與偵測資訊）")
        except Exception as e:
            self.log(f"❌ 存圖失敗：{e}")

    # ------------------------------------------------------------ 主執行緒輪詢
    def _refresh_preview(self):
        """未啟用時也持續顯示 VRChat 畫面，方便確認識別區域選對了。

        重要：這裡一律推送**完整遊戲畫面**，並在上面畫出識別區域的框。
        舊版會把畫面裁到 ROI 才推送，而背景的 bot 迴圈推送的是全幀，
        兩者尺寸不同、交替上螢幕，就是使用者看到的「來回閃動」。
        統一成同一個尺寸後，預覽就完全穩定了。

        預覽不搶焦點（require_clear=False）：玩家可以正常操作電腦。
        """
        if (not self.is_running and self.root.state() != "withdrawn"
                and self._debug_alive):
            frame, _ = self.source.full_frame(require_clear=False)
            if frame is not None:
                display = frame.copy()
                fh, fw = display.shape[:2]
                # 框線粗細隨畫面尺寸自動調整，小視窗也看得清
                thick = max(2, int(round(min(fw, fh) / 260.0)))
                mode = self.settings.get_mode()
                if mode == "manual":
                    roi, roi_frame = self.settings.get_roi()
                    if roi:
                        roi = self._scaled_roi(
                            roi, (frame.shape[1], frame.shape[0]), roi_frame)
                        x, y, w, h = roi
                        x, y = max(0, x), max(0, y)
                        w = min(w, frame.shape[1] - x)
                        h = min(h, frame.shape[0] - y)
                        if w > 0 and h > 0:
                            cv2.rectangle(display, (x, y), (x + w, y + h),
                                          (0, 200, 255), thick)
                elif self._auto_roi:
                    ax, ay, aw, ah = self._auto_roi
                    cv2.rectangle(display, (ax, ay), (ax + aw, ay + ah),
                                  (255, 128, 0), thick)
                self._push_frame(display)
        self.root.after(150, self._refresh_preview)

    def _pump_ui(self):
        self._drain_logs()
        # 標題列顯示最新日誌行（即時）
        if self._latest_log_line:
            self.root.title(self.t("app_title") + "  |  " + self._latest_log_line[:40])
        if self._auto_stopped:
            self._auto_stopped = False
            self.toggle_btn.config(text=self.t("not_running"), bg="#4CAF50")
        self._sync_train_data()
        self.root.after(30, self._pump_ui)

    def _sync_train_data(self):
        """把自訓練樣本實時同步進設定，並節流寫回 config.json。

        使用者要求「自訓練結果要能自己實時更新和調整並且保存下來」：
        worker 每幀都可能新增樣本，這裡每 2 秒比對一次樣本數，
        有變化才記進 settings（真正寫檔由 _schedule_save 的 0.6 秒防抖負責）。
        """
        now = time.time()
        if now - getattr(self, "_train_sync_t", 0.0) < 2.0:
            return
        self._train_sync_t = now
        det = self.detector
        n = len(det._hit_scores) + len(det._miss_scores)
        if n == getattr(self, "_train_sync_n", -1):
            return
        self._train_sync_n = n
        self.settings.set_train_data(det.export_samples())
        if n > 0:
            self._schedule_save()

    # ------------------------------------------------------------ F3
    def _poll_f3(self):
        try:
            import ctypes
            down = bool(ctypes.windll.user32.GetAsyncKeyState(0x72) & 0x8000)
        except Exception:
            down = False
        if down and not self._last_f3:
            self.toggle_bot()
        self._last_f3 = down
        self.root.after(40, self._poll_f3)

    # ------------------------------------------------------------ 啟動檢查
    def _startup_checks(self):
        """啟動時只做「非阻塞」的狀態提示。

        重要：這裡絕對不能用 messagebox.showinfo / showwarning。
        它們是模態對話框，會在 mainloop 之前就把流程卡住，
        使用者看到的就是「彈出首次提示後主視窗再也沒出現」。
        改用寫進日誌的方式，完全不影響主視窗啟動。
        """
        mode = self.settings.get_mode()
        src = self.settings.get_capture_source()[0]
        roi, _fr = self.settings.get_roi()
        if mode == "auto":
            self.log("🌐 目前為「全屏自動」模式：不需要框選，"
                     "會自動在整個畫面找倒計時條。")
        elif roi:
            self.log("✅ 手動框選：已載入上次儲存的識別區域。")
        else:
            self.log("⚠️ 手動框選模式尚未設定區域，"
                     "請按「✂️ 框選識別區域」，或改用「🌐 全屏自動」。")
        if src == "printwindow":
            self.log("✨ 擷取來源：PrintWindow ——"
                     "任何程式蓋住 VRChat 都不影響識別，也無需管理員權限。")
        else:
            self.log("🖥️ 擷取來源：螢幕擷取（若被其他視窗蓋住請改用「PrintWindow」）。")

    # ------------------------------------------------------------ 視窗擷取排除
    def _apply_capture_exclusion(self):
        """讓本工具視窗不被 DXGI/mss 擷取。

        這是本專案最關鍵的一步：工具視窗即使壓在 VRChat 上面，
        擷取結果裡也不會出現它，等同「透明」。
        """
        try:
            hwnd = int(self.root.winfo_id())
        except Exception:
            return
        self.source.set_exclude_window(hwnd)
        ok = enable_capture_exclusion(hwnd)
        # Debug 窗口是獨立 HWND，若已開啟也要一起排除，否則會被自己拍到。
        if self._debug_win is not None:
            try:
                enable_capture_exclusion(int(self._debug_win.winfo_id()))
            except Exception:
                pass
        self._capture_excluded = ok
        # 讓擷取層知道「本工具視窗已對擷取透明」，這樣就不必搶焦點
        self.source.set_capture_excluded(ok)
        if ok:
            self.log("✅ 已啟用視窗擷取排除：工具視窗可以和其他程式一起"
                     "丟到後面，擷取到的仍是純遊戲畫面。")
            # 使用者要求：工具視窗不要永遠置頂，要能和一般視窗一樣被蓋住。
            try:
                self.root.attributes("-topmost", False)
            except Exception:
                pass
        else:
            self.log("⚠️ 本系統不支援視窗擷取排除，請勿讓工具視窗蓋住倒計時條。")

    def _arrange_windows(self):
        """安排視窗層級。

        使用者要求：工具視窗不要永遠置頂，要能和 VRChat 一起丟到後面，
        這樣才能一邊掛機一邊做別的事。

        安全性：本工具視窗已用 WDA_EXCLUDEFROMCAPTURE 排除，
        擷取時它本來就是「透明」的；mss/BitBlt/DXGI 抓的是螢幕像素，
        只要 VRChat 沒有被其他程式完全蓋住，抓到的就是遊戲畫面。
        因此這裡只關閉置頂屬性，不強制抬升任何視窗。
        """
        if not HAS_WIN32:
            return
        try:
            self.root.attributes("-topmost", False)
        except Exception:
            pass

    # ------------------------------------------------------------ 框選
    def select_roi(self):
        if self.is_running:
            messagebox.showwarning("請先停止", "請先停止自動化，再進行框選。")
            return

        if HAS_WIN32 and not self.source.ensure_window():
            messagebox.showerror("找不到 VRChat",
                                 "尚未偵測到 VRChat 視窗。\n請先啟動遊戲。")
            return

        # 關鍵順序：先隱藏工具視窗 → 畫面穩定 → 才擷取 → 最後才開框選視窗
        self.root.withdraw()
        self.root.update()
        time.sleep(0.7)

        # 擷取排除生效時，工具視窗對擷取是透明的，不必搶焦點、不必檢查遮擋。
        # 只有「排除不可用」時才需要把 VRChat 提到最上層。
        if not self._capture_excluded:
            self.source.focus_vrchat()
            clear, blockers = self.source.ensure_unoccluded()
            if not clear and blockers:
                names = "、".join(sorted({t for _, t, _ in blockers})[:4])
                self.log(f"⚠️ 仍有 {len(blockers)} 個視窗壓在遊戲畫面上：{names}")

        self.log("正在取得 VRChat 完整畫面用於框選…")
        frame, src_name = self._wait_full_frame(timeout=10.0,
                                                require_clear=not self._capture_excluded)
        if frame is None:
            self.root.deiconify()
            messagebox.showerror(
                "無法取得畫面",
                "無法取得 VRChat 視窗畫面。\n\n"
                "請確認：\n"
                "1. 遊戲已啟動且不是最小化\n"
                "2. 遊戲使用「視窗化」或「無邊框視窗」模式\n"
                "3. 沒有其他視窗壓在遊戲畫面上")
            self.log("❌ 框選失敗：無法取得 VRChat 畫面。")
            return

        m, s, uniq = image_stats(frame)
        self.log(f"🖼️ 畫面來源 {src_name}：{frame.shape[1]}x{frame.shape[0]}，"
                 f"mean={m:.1f} std={s:.1f} 色數={uniq}")

        try:
            sel = self._ask_region(frame)
        finally:
            self.root.deiconify()

        if sel is None:
            self.log("已取消框選。")
            return

        x, y, w, h = sel
        self.settings.set_roi([x, y, w, h], (frame.shape[1], frame.shape[0]))
        self.settings.save()
        self._show_roi([x, y, w, h])
        self.log(f"✅ 已儲存識別區域：X={x} Y={y} W={w} H={h}（來源：{src_name}）")

    def _wait_full_frame(self, timeout=10.0, require_clear=True):
        deadline = time.time() + timeout
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            frame, src_name = self.source.full_frame(require_clear=require_clear)
            if frame is not None:
                self.log(f"🖼️ 取得畫面成功：{frame.shape}（來源：{src_name}，"
                         f"嘗試 {attempt} 次）")
                return frame, src_name
            # 失敗時重置 PrintWindow 判定，讓下次重新嚴格測試
            if attempt % 4 == 0:
                self.source._pw_available = None
                self.source._pw_tested_hwnd = None
                if require_clear:
                    self.source.focus_vrchat()
            time.sleep(0.25)
        self.log("❌ 無法取得 VRChat 畫面")
        return None, None

    def _ask_region(self, frame):
        """在原圖座標下框選：先縮到螢幕大小再框，避免 OpenCV 內部縮放誤差。

        注意：呼叫此函式前，工具視窗必須已經 withdraw。
        """
        sh = self.root.winfo_screenheight()
        sw = self.root.winfo_screenwidth()
        fh, fw = frame.shape[:2]
        scale = min((sw * 0.85) / fw, (sh * 0.80) / fh, 1.0)
        view = frame if scale >= 1.0 else cv2.resize(
            frame, (int(fw * scale), int(fh * scale)), interpolation=cv2.INTER_AREA)

        hint = view.copy()
        msg = "Drag to select, ENTER to save, ESC/C to cancel"
        cv2.putText(hint, msg, (12, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                    (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(hint, msg, (12, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.65,
                    (0, 255, 255), 1, cv2.LINE_AA)

        title = "Select the countdown bar area"
        cv2.namedWindow(title, cv2.WINDOW_AUTOSIZE)
        cv2.moveWindow(title, max(0, (sw - hint.shape[1]) // 2),
                       max(0, (sh - hint.shape[0]) // 2))
        try:
            cv2.setWindowProperty(title, cv2.WND_PROP_TOPMOST, 1)
        except Exception:
            pass

        try:
            rx, ry, rw, rh = cv2.selectROI(title, hint, showCrosshair=True,
                                           fromCenter=False)
        finally:
            cv2.destroyWindow(title)
            cv2.waitKey(1)

        if rw < 8 or rh < 8:
            return None
        if scale < 1.0:
            rx = int(round(rx / scale))
            ry = int(round(ry / scale))
            rw = int(round(rw / scale))
            rh = int(round(rh / scale))
        rx = max(0, min(rx, fw - 1))
        ry = max(0, min(ry, fh - 1))
        rw = max(8, min(rw, fw - rx))
        rh = max(8, min(rh, fh - ry))
        return rx, ry, rw, rh

    def clear_roi(self):
        self.settings.clear_roi()
        self.settings.save()
        self.roi_label.config(text="識別區域：（未設定）")
        self.log("已清除識別區域。")

    # ------------------------------------------------------------ OSC
    def _sleep(self, seconds):
        """可被 F3／停止鈕打斷的等待，避免停機時還要等完整個流程。"""
        return self._stop_event.wait(max(0.0, float(seconds)))

    def _input_down(self, down):
        """依目前操作模式送出「按下／放開」。

        osc   = 送 /input/UseRight（預設，需 VRChat 開啟 OSC）
        mouse = 直接模擬實體左鍵（不需 OSC，但會佔用滑鼠）
        """
        val = 1 if down else 0
        mode = "osc"
        try:
            mode = self.settings.get_input_mode()
        except Exception:
            pass
        if mode == "mouse":
            self._mouse_left(down)
        else:
            self.osc.send_message(OSC_ADDR, val)

    def _mouse_left(self, down):
        """送出實體左鍵按下／放開（SendInput 的簡化版：mouse_event）。"""
        try:
            user32 = ctypes.windll.user32
            if down:
                user32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
            else:
                user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        except Exception as e:
            self.log(f"❌ 模擬左鍵失敗：{e}")

    def _click(self, hold, label):
        # VRChat 的 /input/* 收的是 int；送 float 會被忽略。
        self._input_down(True)
        self._sleep(max(0.01, hold))
        self._input_down(False)
        if label:
            self.log(label)

    def _cast(self, params):
        self.log(f">>> 拋竿：按住 {params['cast_hold']:.2f}s 後放開")
        self._input_down(True)
        self._sleep(max(0.0, params["cast_hold"]))
        self._input_down(False)

    def _osc_manual(self, pressed):
        """手動送出按鍵，讓使用者自己驗證指令到底有沒有到遊戲。

        跟隨「操作模式」：OSC 模式送 /input/UseRight，模擬左鍵模式直接點擊。
        """
        try:
            self._input_down(bool(pressed))
            mode = "OSC" if self.settings.get_input_mode() == "osc" else "模擬左鍵"
            state = "按下 (1)" if pressed else "放開 (0)"
            self._osc_status.config(text=f"已送出 {mode}  {state}")
            self.log(f"🧪 手動送鍵（{mode}）：{state}")
        except Exception as e:
            self._osc_status.config(text=f"送出失敗：{e}")
            self.log(f"❌ 手動送鍵失敗：{e}")

    def _osc_press(self, _event=None):
        self._osc_down = True
        self._osc_test_btn.config(text="🔻 已按住…放開即收杆", bg="#E65100")
        self._osc_manual(1)

    def _osc_release(self, _event=None):
        if not self._osc_down:
            return
        self._osc_down = False
        self._osc_test_btn.config(text="🎣 按住這裡拋竿（UseRight）",
                                  bg="#FF9800")
        self._osc_manual(0)

    def _osc_release_any(self, _event=None):
        """滑鼠在按鈕外放開時補送 0，避免 UseRight 卡在按住。"""
        if self._osc_down:
            self._osc_release()

    # ------------------------------------------------------------ 啟停
    def toggle_bot(self):
        if self.is_running:
            self._stop()
        else:
            self._start()

    def _start(self):
        if self.detector.tpl_mask is None:
            messagebox.showerror("缺少模板", f"{self.detector.error}\n"
                                            f"請將 {TEMPLATE_NAME} 放在程式同目錄。")
            return
        roi, frame_size = self.settings.get_roi()
        mode = self.settings.get_mode()
        if mode == "manual" and not roi:
            messagebox.showwarning("尚未設定區域",
                                   "手動框選模式需要先設定識別範圍。\n"
                                   "請按「✂️ 框選識別區域」框出範圍，"
                                   "或改用「🌐 全屏自動」。")
            return
        if HAS_WIN32 and not self.source.ensure_window():
            messagebox.showerror("找不到 VRChat", "請先啟動 VRChat 遊戲。")
            return
        if mss is None and not HAS_DXGI:
            messagebox.showerror(
                "缺少擷取元件",
                "缺少 mss 或 windows_capture，無法擷取遊戲畫面。\n"
                "請確認已安裝 mss 套件。")
            return

        self._stop_event.clear()
        self.is_running = True
        # 擷取來源固定為 mss（唯一實測可用者）
        self.source.set_capture_source("screen")
        # 使用者要求：啟用時能自動接上「任意階段」的釣魚流程。
        # 先用 ATTACH 狀態觀察幾帧，判斷目前是「已經在等魚」還是「還沒拋竿」。
        # 這樣就算在收杆動畫、入庫畫面或已經在釣的時候按啟用，也不會亂拋。
        self._state = "ATTACH"
        self._attach_frames = 0
        self._attach_bars = 0
        self._bar_seen_in_hook = False
        self._state_t0 = time.time()
        self._confirm = 0
        self._glyph_confirm = 0
        self._retries = 0
        self._bar_lost_since = None
        self._grab_fails = 0
        self._roi_misses = 0
        self._warned_strip = False
        self._auto_roi = None          # 全屏自動模式下動態縮小的識別框
        self._search_since = time.time()   # 開始「找不到條」的時刻
        self._search_warned = False
        self._narrow_misses = 0
        self._auto_stopped = False
        self.toggle_btn.config(text="已啟用 (F3 切換)", bg="#F44336")
        self._worker = threading.Thread(target=self._bot_loop_guarded,
                                        daemon=True)
        self._worker.start()
        backend = {"printwindow": "PrintWindow", "screen": "螢幕擷取"}.get(
            src, "螢幕擷取")
        self.log(f"▶ 自動化已啟動（擷取：{backend}，"
                 f"識別模式：{'全屏自動' if mode == 'auto' else '手動框選'}，"
                 f"視窗排除：{'已啟用' if self._capture_excluded else '未啟用'}）。")

    def _stop(self):
        self.is_running = False
        self._stop_event.set()
        self.toggle_btn.config(text="未啟用 (F3 切換)", bg="#4CAF50")
        self.log("⏹ 自動化已停止。")

    def _scaled_roi(self, roi, frame_size, roi_frame):
        """解析度改變時按比例換算已儲存的區域。"""
        if not roi_frame or frame_size == roi_frame:
            return roi
        sx = frame_size[0] / float(roi_frame[0])
        sy = frame_size[1] / float(roi_frame[1])
        x, y, w, h = roi
        return [int(x * sx), int(y * sy),
                max(8, int(w * sx)), max(8, int(h * sy))]

    # ------------------------------------------------------------ 主迴圈
    def _bot_loop_guarded(self):
        """包一層例外保護：worker 若崩潰，把原因寫進日誌而不是靜默死亡。

        先前 _show_mask 未初始化造成 AttributeError，執行緒直接消失，
        使用者只看到「畫面凍結、無法開始偵測」，日誌卻毫無線索。
        """
        try:
            self._bot_loop()
        except Exception:
            import traceback
            err = traceback.format_exc()
            for line in err.strip().splitlines():
                self.log("❌ " + line)
            self.log("❌ 自動化執行緒異常終止，已自動停止。")
            self._auto_stopped = True
            self.is_running = False
            self._stop_event.set()

    def _bot_loop(self):
        roi, roi_frame = self.settings.get_roi()
        resolved = None

        while not self._stop_event.is_set() and self.is_running:
            params = self.settings.snapshot()
            mode = self.settings.get_mode()
            # 「只等 !!」流程：條不在時的全域 !! 路徑放寬到使用者門檻，
            # 否則條沒出現就永遠等不到訊號。逐幀同步（成本可忽略）。
            try:
                self.detector.glyph_floor = (
                    float(params["match_threshold"])
                    if self.settings.get_detect_flow() == "glyph" else None)
            except Exception:
                self.detector.glyph_floor = None

            # 解析度與框選當時不同時，按比例換算區域
            if resolved is None:
                shape = self.source.frame_shape()
                if shape is not None:
                    resolved = self._scaled_roi(roi, shape, roi_frame)
                    if roi and resolved != list(roi):
                        self.log(f"⚠️ 畫面解析度改變，識別區域已按比例換算為 "
                                 f"X={resolved[0]} Y={resolved[1]} "
                                 f"W={resolved[2]} H={resolved[3]}")

            # ---- 決定這一幀要抓哪個範圍 ----
            # 手動框選：固定用使用者框的區域。
            # 全屏自動：先抓完整畫面全螢幕搜尋；一旦找到條，就把範圍縮小到
            #           「條 + 可能出現驚嘆號的區域」以節省效能；
            #           條消失就恢復全畫面搜尋。
            if mode == "manual":
                grab_roi = resolved if resolved is not None else roi
            else:
                grab_roi = self._auto_roi     # None 代表全畫面

            frame = self.source.get(grab_roi)
            if frame is None:
                # 抓不到畫面時仍要推幀並推進狀態機，否則監控畫面凍結且機器人永遠卡在 IDLE
                self._grab_fails += 1
                if self._grab_fails in (5, 30, 150):
                    ex = "已啟用" if self._capture_excluded else "未啟用"
                    self.log(f"⚠️ 連續 {self._grab_fails} 次取不到遊戲畫面"
                             f"（擷取排除：{ex}）。"
                             f"請確認 VRChat 沒有最小化、且不是獨佔全螢幕。")
                # 顯示最後一幀或預留畫面，讓監控不凍結
                display = np.zeros((WIN_H, WIN_W, 3), dtype=np.uint8)
                cv2.putText(display, "Waiting for VRChat frame...", (20, WIN_H // 2),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.8, (200, 200, 200), 2)
                self._push_frame(display)
                # 仍推進狀態機，不要 continue（否則機器人不會進入釣魚流程）
                det = Detection()
                now = time.time()
                ox = int(grab_roi[0]) if grab_roi else 0
                oy = int(grab_roi[1]) if grab_roi else 0
            else:
                if self._grab_fails:
                    if self._grab_fails >= 5:
                        self.log(f"✅ 已恢復取像（先前失敗 {self._grab_fails} 次）。")
                    self._grab_fails = 0
                # 幾何門檻必須用「裁切前的原始畫面」換算，否則手動框小範圍
                # 會讓 h_max/w_max 變小，同一個條反而更容易被判失敗。
                try:
                    shape = self.source.frame_shape()
                except Exception:
                    shape = None
                if shape is not None:
                    Detector._ref_frame_size = (int(shape[1]), int(shape[0]))
                det = self.detector.analyze(frame, want_masks=self._show_mask)
                now = time.time()
                ox = int(grab_roi[0]) if grab_roi else 0
                oy = int(grab_roi[1]) if grab_roi else 0

            # ---- 全屏自動：找到條 → 縮小範圍；條不見 → 恢復全屏 ----
            if mode == "auto":
                if det.bar is not None:
                    self._search_since = now
                    self._search_warned = False
                    self._narrow_misses = 0
                    # 條在「本幀座標」的位置，換算回全幀後再往外擴
                    bx, by, bw, bh = det.bar
                    bx += ox
                    by += oy
                    shape = self.source.frame_shape()
                    fw = shape[0] if shape else frame.shape[1] + ox
                    fh = shape[1] if shape else frame.shape[0] + oy
                    # 驚嘆號可能出現在條的上方與左右，往下也留一點（條本身高度）
                    pad_x = max(24, int(bw * 0.9))
                    pad_top = max(48, int(bh * 6))
                    pad_bot = max(28, int(bh * 3))
                    nx = max(0, bx - pad_x)
                    ny = max(0, by - pad_top)
                    nw = min(fw - nx, bw + pad_x * 2)
                    nh = min(fh - ny, bh + pad_top + pad_bot)
                    if nw > 24 and nh > 24:
                        self._auto_roi = [nx, ny, nw, nh]
                else:
                    # 連續幾幀都找不到條，才放棄縮小範圍，避免一時抖動就全屏掃描
                    if self._auto_roi is not None:
                        self._narrow_misses += 1
                        if self._narrow_misses >= 3:
                            self._auto_roi = None
                            self._narrow_misses = 0
                            self.log("🔎 縮小範圍內未見倒計時條，恢復全屏搜尋。")

                # 搜索超時：長時間完全找不到條就自動停用，避免無限空轉
                timeout = float(params.get("search_timeout", 0.0) or 0.0)
                if timeout > 0 and self._state in ("WAIT_BAR", "WATCH", "ATTACH"):
                    if now - self._search_since > timeout:
                        self.log(f"⏱ 已連續 {timeout:.0f} 秒搜不到倒計時條，"
                                 f"自動停用（可在參數區調整「搜索超時停用」）。")
                        self._auto_stopped = True
                        self.is_running = False
                        self._stop_event.set()
                        return
                    elif (not self._search_warned
                          and now - self._search_since > timeout * 0.5):
                        self._search_warned = True
                        self.log(f"⚠️ 已 {timeout * 0.5:.0f} 秒找不到倒計時條，"
                                 f"再 {timeout * 0.5:.0f} 秒將自動停用。")

            # ---- 手動框選：沿用「框太小就改用中央大範圍」的救援 ----
            if mode == "manual" and det.bar is None \
                    and self._state in ("WAIT_BAR", "WATCH"):
                self._roi_misses += 1
                if self._roi_misses >= 4:
                    self._roi_misses = 0
                    shape = self.source.frame_shape()
                    if shape is not None:
                        cw, ch = shape
                        wide = [0, int(ch * 0.15), cw, int(ch * 0.70)]
                        sf = self.source.get(wide)
                        if sf is not None:
                            sdet = self.detector.analyze(sf)
                            if sdet.bar is not None:
                                wx, wy = wide[0], wide[1]
                                sb = sdet.bar
                                sdet.bar = (sb[0] + wx, sb[1] + wy, sb[2], sb[3])
                                if sdet.glyph_box is not None:
                                    gb = sdet.glyph_box
                                    sdet.glyph_box = (gb[0] + wx, gb[1] + wy,
                                                      gb[2], gb[3])
                                det = sdet
                                ox, oy = wx, wy
                                if not self._warned_strip:
                                    self._warned_strip = True
                                    self.log(
                                        "⚠️ 目前的框選區域找不到倒計時條，"
                                        "已自動改用畫面中央大範圍偵測。"
                                        + self.t("roi_reselect_tip"))
            elif det.bar is not None:
                self._roi_misses = 0

            # ---- 顯示：一律用「完整遊戲畫面」，尺寸永遠一致 ----
            # 舊版顯示 ROI 裁切幀，與預覽的全幀交替推送 → 來回閃動。
            display = None
            if self._show_mask and det.blue_mask is not None:
                display = cv2.cvtColor(det.blue_mask, cv2.COLOR_GRAY2BGR)
                if det.warm_mask is not None and \
                        det.warm_mask.shape == display.shape[:2]:
                    display[det.warm_mask > 0] = (0, 255, 255)
            if display is None:
                full = self.source.full_frame(require_clear=False)[0]
                display = full.copy() if full is not None else frame.copy()

            # 偵測是在「抓圖範圍」上做的，標註要平移回全幀座標
            shift = (ox, oy)

            if det.bar is not None:
                x, y, w, h = det.bar
                x += shift[0]
                y += shift[1]
                cv2.rectangle(display, (x, y), (x + w, y + h), (0, 255, 0), 2)
                if det.glyph_box is not None:
                    gx, gy, gw, gh = det.glyph_box
                    gx += shift[0]
                    gy += shift[1]
                    cv2.rectangle(display, (gx, gy), (gx + gw, gy + gh),
                                  (0, 0, 255), 2)
                if det.score > 0:
                    cv2.putText(display, f"{det.score:.2f}",
                                (x, max(12, y - 6)), cv2.FONT_HERSHEY_SIMPLEX,
                                0.5, (0, 255, 255), 1, cv2.LINE_AA)

            # 全屏自動模式下，把目前「實際識別範圍」畫出來，方便確認縮小是否正確
            if mode == "auto" and self._auto_roi:
                ax, ay, aw, ah = self._auto_roi
                cv2.rectangle(display, (ax, ay), (ax + aw, ay + ah),
                              (255, 128, 0), 1)
                cv2.putText(display, "AUTO", (ax + 2, max(10, ay - 4)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.4, (255, 128, 0), 1,
                            cv2.LINE_AA)

            self._push_frame(display)
            self._tick(det, params, now)
            # 監視階段（等驚嘆號）要把幀率拉到最高：
            # 驚嘆號只閃一下，20 FPS 很可能整段錯過，所以這裡幾乎不睡。
            # 空等階段才放慢，避免無謂吃滿 CPU。
            if self._state == "WATCH":
                time.sleep(0.005)
            else:
                time.sleep(0.05)

    def _push_frame(self, img):
        # 監控畫面只存在於 Debug 窗口：沒開就不必組幀，省 CPU。
        # 注意：本方法由 worker thread 呼叫，只能讀 _debug_alive 旗標，
        # 絕對不能呼叫 _debug_open()（那會碰 Tk，導致 GUI 凍結）。
        if not self._debug_alive:
            return
        now = time.time()
        if now - self._last_image_put < 0.03:      # 上限約 30 fps，避免吃滿 CPU
            return
        self._last_image_put = now
        # 實際顯示幀率：用最近 30 個「真正送進佇列」的時間戳算，
        # 這是使用者眼睛看到的更新率，不是理論上限。
        self._fps_time_win.append(now)
        if len(self._fps_time_win) > 30:
            self._fps_time_win.pop(0)
        if len(self._fps_time_win) >= 2:
            span = self._fps_time_win[-1] - self._fps_time_win[0]
            if span > 0:
                self._fps_value = (len(self._fps_time_win) - 1) / span
        try:
            if self._ui_queue.full():
                try:
                    self._ui_queue.get_nowait()
                except queue.Empty:
                    pass
            self._ui_queue.put_nowait(img)
        except queue.Full:
            pass

    # ------------------------------------------------------------ 狀態機
    def _tick(self, det, params, now):
        threshold = float(params["match_threshold"])
        # 自適應：若學習器已累積足夠樣本並找到更好的分界，就採用它。
        # 使用者要求「工具能自行改善識別率」，這裡是實際生效點。
        if getattr(self.detector, "_adaptive_on", False):
            learned = self.detector.effective_threshold
            if abs(learned - threshold) > 0.01:
                threshold = learned
        confirm_n = max(1, int(params["confirm_frames"]))

        if self._state == "IDLE":
            self._state = "CASTING"
            self._state_t0 = now

        # ---------- 保險：驚嘆號 (!!) 全域攔截 ----------
        # 使用者明確要求：無論用哪一套流程，只要捕捉到 !! 就立刻切換到
        # 收杆步驟（最高優先），收杆後再回到當前流程繼續跑。
        #
        # 來源分兩種：
        #   • 條在 → _find_glyph 的相對色相路徑，準確度高，單幀即可。
        #   • 條不在 → _find_glyph_global 的全域備援，誤判風險較高，
        #     要求連續 2 幀確認，且分數要過更嚴的全域門檻。
        # REELING 期間不再重複觸發，避免連點。
        # 「只等 !!」流程沒有條內比對可用，若沿用全域備援的嚴格門檻
        # （min 0.55）會常常等不到，因此該流程改用使用者門檻，
        # 但仍要求連續 2 幀確認，避免暖色雜物誤觸發。
        _glyph_flow = (self.settings.get_detect_flow() == "glyph")
        if det.glyph_box is not None and self._state != "REELING":
            if _glyph_flow and det.bar is None:
                gthr = float(threshold)
                need = 2
            else:
                gthr = self.detector._global_threshold()
                need = 1 if (det.bar is not None and not det.glyph_global) else 2
            if det.score >= gthr:
                self._glyph_confirm += 1
            else:
                self._glyph_confirm = 0
            if self._glyph_confirm >= need:
                self._glyph_confirm = 0
                self._state = "REELING"
                self._state_t0 = now
                self._confirm = 0
                src = "全域備援" if det.glyph_global else "條內比對"
                self.log(f"🎣 偵測到驚嘆號 (!!)（{src} 匹配 "
                         f"{det.score:.2f}），立即切換到收杆階段。")
                # ⚠️ 自訓練的「命中樣本」只能在這裡記。
                # 這條攔截發生在流程判斷之前，一旦命中就直接 return，
                # 條流程 WATCH 分支的 learn_hit 永遠到不了 —— 這正是
                # 1.9.1 匯出的訓練結果 hit_scores 為 null 的原因
                # （adaptive_on=true、miss 收了 120 筆、門檻卻 delta=0.0）。
                try:
                    self.detector.learn_hit(det.score)
                except Exception:
                    pass
                self._do_reel(params)
                return
        else:
            self._glyph_confirm = 0

        # ---------- 只等 !! 流程（使用者新增的第二套流程）----------
        # 不要求看見倒計時條：拋竿 → 等 !! → 收杆 → 入庫 → 重拋。
        # 條若出現只當成「已進入等待」的提示，不作為必要條件。
        if self.settings.get_detect_flow() == "glyph":
            if self._state in ("IDLE", "ATTACH"):
                self._state = "CASTING"
                self._state_t0 = now
                return
            if self._state == "RECAST_WAIT":
                if now - self._state_t0 >= float(params.get("recast_delay", 0.5)):
                    self._state = "CASTING"
                    self._state_t0 = now
                return
            if self._state == "CASTING":
                self._cast(params)
                self._state = "WAIT_HOOK"
                self._state_t0 = now
                self._confirm = 0
                return
            if self._state == "WAIT_HOOK":
                if det.bar is not None and not self._bar_seen_in_hook:
                    self._bar_seen_in_hook = True
                    self.log("⏱ 倒計時條出現，開始等 !! 出現即收杆。")
                # 「只等 !!」流程也要餵未命中樣本，否則自訓練只有命中、
                # 沒有未命中，兩群無法分開（條流程靠 WATCH 分支餵 miss，
                # 這個流程原本完全沒有對應的記錄點）。
                if det.score > 0.02 and det.glyph_box is None:
                    try:
                        self.detector.learn_miss(det.score)
                    except Exception:
                        pass
                # 逾時仍未等到 !! → 重新拋竿（沿用「最大重試次數」限制）
                if now - self._state_t0 > float(params["retry_timeout"]):
                    self._retries += 1
                    if self._retries >= int(params["max_retry"]):
                        self.log(f"❌ 已重試 {self._retries} 次仍未等到 !!，自動停止。")
                        self._auto_stopped = True
                        self.is_running = False
                        self._stop_event.set()
                        return
                    self.log(f"⚠️ 未等到 !!，重新拋竿 "
                             f"({self._retries}/{int(params['max_retry'])})")
                    self._state = "CASTING"
                    self._state_t0 = now
                    self._bar_seen_in_hook = False
                return
            if self._state == "REELING":
                # _do_reel 已同步完成（含 reel_wait / store_wait）
                self.log("✔ 收杆與入庫完成，準備再次拋竿。")
                self._retries = 0
                self._state = "RECAST_WAIT"
                self._state_t0 = now
                self._bar_seen_in_hook = False
                return
            # 從條流程切過來時殘留的狀態（WATCH / WAIT_BAR 等）：
            # 一律回到「等 !!」，不要卡死在不存在於本流程的狀態裡。
            self._state = "WAIT_HOOK"
            self._state_t0 = now
            return

        # ---------- 接續：判斷目前流程跑到哪裡 ----------
        # 使用者要求「啟用時自動接上任意階段」。先觀察約 0.6 秒：
        #   • 看得到倒計時條 → 已經在等魚，直接進 WATCH，不要重拋
        #   • 看不到條       → 多半還沒拋竿（或已結束），從拋竿開始
        if self._state == "ATTACH":
            self._attach_frames += 1
            if det.bar is not None:
                self._attach_bars += 1
            if self._attach_frames >= 12:
                if self._attach_bars >= 6:
                    self._state = "WATCH"
                    self._state_t0 = now
                    self._bar_lost_since = None
                    self.log("🔗 偵測到倒計時條，直接接上「等待上鉤」階段。")
                else:
                    self._state = "CASTING"
                    self._state_t0 = now
                    self.log("🔗 未見倒計時條，從「拋竿」階段開始。")
            return

        # ---------- 重拋前的緩衝等待 ----------
        # 使用者反映：條一消失就立刻重拋，遊戲動作會來不及觸發。
        # 這裡留一小段緩衝讓上一竿動畫收尾，同時若條又出現就回到監視。
        if self._state == "RECAST_WAIT":
            if det.bar is not None:
                self._state = "WATCH"
                self._state_t0 = now
                self._bar_lost_since = None
                self.log("🔗 倒計時條仍在，繼續等待上鉤。")
                return
            if now - self._state_t0 >= float(params.get("recast_delay", 0.5)):
                self._state = "CASTING"
                self._state_t0 = now
            return

        # ---------- 拋竿 ----------
        if self._state == "CASTING":
            self._cast(params)
            self._state = "WAIT_BAR"
            self._state_t0 = now
            self._confirm = 0
            self._bar_lost_since = None
            return

        # ---------- 等待條出現 ----------
        if self._state == "WAIT_BAR":
            if det.bar is not None:
                self._state = "WATCH"
                self._state_t0 = now
                self._bar_lost_since = None
                self.log("✅ 倒計時條已出現，開始監視上鉤。")
                return
            if now - self._state_t0 > float(params["retry_timeout"]):
                self._retries += 1
                if self._retries >= int(params["max_retry"]):
                    self.log(f"❌ 已重試拋竿 {self._retries} 次仍無倒計時條，自動停止。")
                    self._auto_stopped = True
                    self.is_running = False
                    self._stop_event.set()
                    return
                self.log(f"⚠️ 未見倒計時條，重新拋竿 "
                         f"({self._retries}/{int(params['max_retry'])})")
                self._state = "CASTING"
            return

        # ---------- 監視條上的驚嘆號 ----------
        if self._state == "WATCH":
            if det.bar is None:
                if self._bar_lost_since is None:
                    self._bar_lost_since = now
                elif now - self._bar_lost_since > float(params["lost_grace"]):
                    self.log("倒計時條消失，魚可能已逃走，準備重新拋竿。")
                    self._state = "RECAST_WAIT"
                    self._state_t0 = now
                    self._bar_lost_since = None
                    self._confirm = 0
                return

            self._bar_lost_since = None
            if det.score >= threshold:
                self._confirm += 1
                if self._confirm >= confirm_n:
                    self.log(f"🎣 上鉤！(匹配 {det.score:.2f}，"
                             f"連續 {self._confirm} 幀確認)")
                    self.detector.learn_hit(det.score)
                    self._state = "REELING"
                    self._state_t0 = now
                    self._confirm = 0
                    self._do_reel(params)
            else:
                # 只把「明顯偏低」的樣本餵給學習器，避免把正常波動當成未命中
                if det.score > 0.02:
                    self.detector.learn_miss(det.score)
                self._confirm = 0
                # 保險：條還在但一直沒上鉤，超過時限就重拋，避免卡死。
                if now - self._state_t0 > float(params["retry_timeout"]):
                    self.log("⚠️ 倒計時條逾時仍未上鉤，重新拋竿。")
                    self._state = "CASTING"
                    self._state_t0 = now
                    self._confirm = 0
            return

        # ---------- 收杆流程 ----------
        # 使用者反映「吊起魚了但步驟跑亂」。根因是收杆後立刻又拋竿，
        # 此時遊戲還在播「上鉤 → 入庫」動畫，倒計時條也還沒消失，
        # 於是新的一竿和舊動畫打架。
        # 修正：收杆後先等「倒計時條確實消失」，再進入下一竿。
        if self._state == "REELING":
            if det.bar is not None:
                # 條還在 = 動畫未結束，繼續等
                if now - self._state_t0 > float(params["retry_timeout"]):
                    self.log("⚠️ 收杆後倒計時條仍未消失，強制重新拋竿。")
                    self._state = "CASTING"
                    self._state_t0 = now
                    self._retries = 0
                return
            self.log("✔ 收杆與入庫完成，準備再次拋竿。")
            self._retries = 0
            # 使用者反映：條一消失就立刻重拋，遊戲動作來不及觸發。
            # 先進 RECAST_WAIT 等一小段時間，讓上一竿的動畫收尾。
            self._state = "RECAST_WAIT"
            self._state_t0 = now
            return

    def _do_reel(self, params):
        hold = float(params["click_hold"])
        self._click(hold, ">>> 收杆：點擊右鍵")
        self._sleep(params["reel_wait"])
        self._click(hold, ">>> 入庫：點擊右鍵")
        self._sleep(params["store_wait"])

    # ------------------------------------------------------------ 關閉
    def on_close(self):
        self.is_running = False
        self._stop_event.set()
        if self._save_job is not None:
            self.root.after_cancel(self._save_job)
            self._save_job = None
        self._close_debug_window()
        self.source.stop()
        self.settings.save()
        self.root.destroy()


# ======================================================================
#  自我驗證（不開 GUI，不需要遊戲）
# ======================================================================
def run_selftest(base_dir):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    tpl_path = os.path.join(base_dir, TEMPLATE_NAME)
    det = Detector(tpl_path)
    if det.tpl_mask is None:
        print(f"[FAIL] 模板載入失敗：{det.error}")
        return 1

    print(f"[ok] 模板 {det.tpl_mask.shape[1]}x{det.tpl_mask.shape[0]}，"
          f"前景 {det.tpl_area} px")

    # 量測過的色偏表：藍條 H/S、灰段 H/S/V、驚嘆號 H/S/V
    casts = {
        "neutral":        ((105, 204), (0, 0, 95), (26, 157, 253)),
        "mild warm":      ((104, 186), (10, 68, 109), (24, 173, 255)),
        "extreme sunset": ((95, 121), (10, 158, 137), (21, 202, 255)),
        "extreme night":  ((109, 231), (110, 149, 137), (55, 83, 208)),
        "green fog":      ((88, 206), (60, 109, 133), (39, 178, 255)),
        "very washed":    ((105, 206), (0, 0, 58), (26, 157, 156)),
        "desat+dim":      ((105, 204), (0, 0, 47), (26, 158, 126)),
    }

    def hsv2bgr(h, s, v):
        return cv2.cvtColor(np.uint8([[[h, s, v]]]),
                            cv2.COLOR_HSV2BGR)[0, 0].astype(np.float32)

    # 真實模板的黃色像素（貼進合成畫面的驚嘆號，避免用方塊近似形狀）
    tpl_src = cv2.imread(tpl_path, cv2.IMREAD_UNCHANGED)
    tpl_bgr = cv2.cvtColor(tpl_src, cv2.COLOR_BGRA2BGR) \
        if tpl_src.shape[2] == 4 else tpl_src

    def paste_glyph(frame, x, y, yellow_hsv, scale):
        """把真實模板的『顏色遮罩形狀』貼到 (x, y)，只換成受色偏影響的顏色。"""
        m = det.tpl_mask
        if scale != 1.0:
            m = cv2.resize(m, (max(4, int(m.shape[1] * scale)),
                               max(4, int(m.shape[0] * scale))),
                           interpolation=cv2.INTER_NEAREST)
        ys, xs = np.nonzero(m)
        if len(xs) == 0:
            return
        # 用模板自身的亮度變化保留抗鋸齒，整體染成該次色偏的黃色
        src = cv2.cvtColor(tpl_bgr, cv2.COLOR_BGR2GRAY)
        if scale != 1.0:
            src = cv2.resize(src, (m.shape[1], m.shape[0]),
                             interpolation=cv2.INTER_LINEAR)
        shade = (src[ys, xs].astype(np.float32) / 255.0)[:, None]
        colour = np.array(hsv2bgr(*yellow_hsv), np.float32)[None, :]
        pix = np.clip(colour * (0.55 + 0.45 * shade), 0, 255).astype(np.uint8)
        H, W = frame.shape[:2]
        ty = np.clip(ys + y, 0, H - 1)
        tx = np.clip(xs + x, 0, W - 1)
        frame[ty, tx] = pix

    def render(name, glyph=True, seed=0, scale=1.0):
        (bh, bs), (gh, gs, gv), (yh, ys, yv) = casts[name]
        rng = np.random.default_rng(seed)
        H, W = 420, 700
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        base = 55 + 40 * (xx / W) + 25 * np.sin(yy / 60.0)
        f = np.dstack([base * 0.9, base, base * 1.1])
        f += rng.normal(0, 3, (H, W, 3))
        f = np.clip(f, 0, 255).astype(np.uint8)

        x0, y0, bw = 200, 300, 300
        bh_ = max(6, int(14 * scale))
        f[y0:y0 + bh_, x0:x0 + int(bw * 0.45)] = \
            hsv2bgr(bh, bs, 255).astype(np.uint8)
        f[y0:y0 + bh_, x0 + int(bw * 0.45):x0 + bw] = \
            hsv2bgr(gh, gs, gv).astype(np.uint8)

        if glyph:
            gw = int(det.tpl_mask.shape[1] * scale)
            gx = x0 + bw // 2 - gw // 2
            gy = y0 - int(det.tpl_mask.shape[0] * scale) - max(2, int(4 * scale))
            paste_glyph(f, gx, gy, (yh, ys, yv), scale)

        # 干擾物：亮 UI 條、暗條、淺灰條、暖色招牌
        f[60:78, 40:150] = (235, 235, 235)
        f[350:364, 560:660] = (30, 30, 30)
        f[380:392, 80:230] = (150, 150, 150)
        f[110:170, 470:510] = hsv2bgr(yh, ys, yv).astype(np.uint8)
        return f

    failures = 0
    print("\n%-16s %-7s %-7s %-8s %-8s %s"
          % ("cast", "bar", "score", "noglyph", "margin", "verdict"))
    for name in casts:
        d1 = det.analyze(render(name, glyph=True))
        d0 = det.analyze(render(name, glyph=False, seed=5))
        s1, s0 = d1.score, d0.score
        ok = d1.bar is not None and s1 >= 0.45 and s1 > s0 + 0.2
        if not ok:
            failures += 1
        print("%-16s %-7s %-7.3f %-8.3f %-8.3f %s"
              % (name, d1.bar is not None, s1, s0, s1 - s0,
                 "OK" if ok else "FAIL"))

    # 幾何：不同大小都要能抓到（原本的 bug 就是死在這裡）
    print("\n縮放測試 (條與驚嘆號等比放大/縮小)：")
    for scale in (0.7, 1.0, 1.5):
        d = det.analyze(render("neutral", glyph=True, scale=scale))
        ok = d.bar is not None and d.score >= 0.45
        if not ok:
            failures += 1
        print("  scale %.1f -> bar=%-5s score=%.3f  %s"
              % (scale, d.bar is not None, d.score, "OK" if ok else "FAIL"))

    print("\n" + ("✅ 全部通過" if failures == 0
                  else f"❌ {failures} 項失敗"))

    if failures:
        return 1
    return run_simulation(base_dir)


def run_simulation(base_dir):
    """用假的 OSC 與合成畫面，跑完整「拋竿→等條→上鉤→收杆→再拋竿」流程。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    import types

    sent = []

    class FakeOsc:
        def send_message(self, addr, value):
            sent.append((addr, value))

    class Stub:
        pass

    # 直接借用 FishingBotApp 的方法，但不需要 Tk
    stub = Stub()
    stub._state = "IDLE"
    stub._state_t0 = 0.0
    stub._confirm = 0
    stub._glyph_confirm = 0
    stub._retries = 0
    stub._bar_lost_since = None
    stub._auto_stopped = False
    stub.is_running = True
    stub._stop_event = threading.Event()
    stub.osc = FakeOsc()
    stub.detector = types.SimpleNamespace(
        _adaptive_on=False, effective_threshold=0.45,
        _global_threshold=lambda: 0.57,
        learn_hit=lambda s: None, learn_miss=lambda s: None)
    stub.log = lambda msg: print("   | " + msg)
    # _tick 會讀「目前流程」，這裡給一個固定回傳 bar 的假 settings，
    # 讓狀態機模擬不需要真的 Settings／Tk。
    stub.settings = types.SimpleNamespace(
        get_detect_flow=lambda: "bar", get_input_mode=lambda: "osc")
    stub._bar_seen_in_hook = False
    stub._cast = lambda p: (
        stub.osc.send_message(OSC_ADDR, 1),
        stub.osc.send_message(OSC_ADDR, 0),
    )
    stub._do_reel = lambda p: (
        stub.osc.send_message(OSC_ADDR, 1),
        stub.osc.send_message(OSC_ADDR, 0),
    )
    stub._click = lambda hold, label: None
    stub._tick = types.MethodType(FishingBotApp._tick, stub)

    params = {
        "match_threshold": 0.45, "confirm_frames": 1,
        "retry_timeout": 15.0, "max_retry": 5,
        "lost_grace": 2.0, "cast_hold": 0.5,
        "click_hold": 0.05, "reel_wait": 1.0, "store_wait": 1.0,
        "search_timeout": 60.0,
    }

    class D:
        def __init__(self, bar=False, score=0.0,
                     glyph=False, glyph_global=False):
            self.bar = (10, 100, 200, 12) if bar else None
            self.score = score
            self.glyph_box = ((40, 60, 20, 30) if glyph else None)
            self.glyph_global = bool(glyph_global)

    print("\n=== 狀態機模擬 ===")
    t = 0.0
    steps = [
        (D(),             "無條：應拋竿"),
        (D(),             "無條：等待中"),
        (D(bar=True),     "條出現：開始監視"),
        (D(bar=True, score=0.12), "無驚嘆號"),
        (D(bar=True, score=0.12), "無驚嘆號"),
        (D(bar=True, score=0.97), "命中 -> 單幀立即收杆"),
        (D(),             "條消失"),
    ]
    for det, note in steps:
        t += 0.1
        before = stub._state
        stub._tick(det, params, t)
        print(f"  {note:<28} {before:>8} -> {stub._state:<8} osc={len(sent)}")

    # REELING 之後會先進 RECAST_WAIT 緩衝，再轉 CASTING
    ok = stub._state in ("CASTING", "RECAST_WAIT") and len(sent) >= 4
    print("  OSC 呼叫次數 =", len(sent), "（拋竿 2 次訊號 + 收杆 2 次訊號 = 4）")

    # ---- 保險：全域 !! 攔截（不依賴倒計時條）----
    # 模擬「畫面沒有條、但出現 !!」的情況：
    #   第 1 幀不應收杆（需連續 2 幀確認），第 2 幀必須切到 REELING。
    stub3 = Stub()
    stub3.__dict__.update(stub.__dict__)
    stub3._state = "WATCH"
    stub3._state_t0 = 0.0
    stub3._confirm = 0
    stub3._glyph_confirm = 0
    stub3._bar_lost_since = None
    stub3.is_running = True
    stub3._stop_event = threading.Event()
    sent3 = []

    class FakeOsc3(FakeOsc):
        def send_message(self, *a):
            sent3.append(a)

    stub3.osc = FakeOsc3()
    stub3.log = lambda msg: None
    stub3._cast = lambda p: None
    stub3._do_reel = lambda p: (
        stub3.osc.send_message(OSC_ADDR, 1),
        stub3.osc.send_message(OSC_ADDR, 0),
    )
    stub3._click = lambda hold, label: None
    stub3._tick = types.MethodType(FishingBotApp._tick, stub3)

    stub3._tick(D(glyph=True, glyph_global=True, score=0.90), params, 1.00)
    first_state = stub3._state
    stub3._tick(D(glyph=True, glyph_global=True, score=0.90), params, 1.05)
    second_state = stub3._state
    # 接着跑：條消失後應離開 REELING，繼續下一竿
    stub3._tick(D(), params, 1.10)
    after_state = stub3._state
    global_ok = (first_state == "WATCH"
                 and second_state == "REELING"
                 and after_state in ("RECAST_WAIT", "CASTING")
                 and len(sent3) >= 2)
    print(f"  全域 !! 攔截: 第1幀={first_state} 第2幀={second_state} "
          f"之後={after_state} osc={len(sent3)}")
    if not global_ok:
        ok = False

    # 逾時重試 -> 自動停止
    stub2 = Stub()
    stub2.__dict__.update(stub.__dict__)
    stub2._state, stub2._state_t0 = "WAIT_BAR", 0.0
    stub2._retries = 0
    stub2._auto_stopped = False
    stub2.is_running = True
    stub2._stop_event = threading.Event()
    stub2.log = lambda msg: None
    stub2._tick = types.MethodType(FishingBotApp._tick, stub2)
    # 每次前進 10 秒（> 逾時），但重試之間會插入一次 CASTING，
    # 所以要多跑幾輪才會累積到 max_retry
    for i in range(24):
        stub2._tick(D(), params, 100.0 + i * 10.0)
    stopped = (not stub2.is_running) and stub2._auto_stopped
    print(f"  逾時重試上限 -> 自動停止: {stopped} "
          f"(重試 {stub2._retries}/{params['max_retry']})")
    if not stopped:
        ok = False

    print("\n" + ("✅ 流程模擬通過" if ok else "❌ 流程模擬失敗"))
    return 0 if ok else 1


# ======================================================================
def _app_dir():
    """程式所在目錄（打包成 exe 後仍可寫入設定檔的地方）。

    重點：
      • 打包後（PyInstaller）範本檔在 sys._MEIPASS（唯讀暫存目錄），
        但設定檔必須寫在 exe 旁邊，否則每次重開都會遺失。
      • 直接跑 .py 時就是腳本所在目錄。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _resource_dir():
    """唯讀資源（exclamation.png 範本）所在目錄。"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", _app_dir())
    return _app_dir()


def main(argv=None):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--selftest", action="store_true",
                        help="執行偵測核心的離線驗證後結束")
    args = parser.parse_args(argv)

    base_dir = _app_dir()
    os.chdir(base_dir)
    # 雙擊 .py 時 python.exe 會帶一個黑色控制台窗口；這裡立刻脫離，
    # 讓使用者只看到 GUI 主視窗，不會殘留黑框。
    try:
        ctypes.windll.kernel32.FreeConsole()
    except Exception:
        pass
    # 讓 Detector 找得到唯讀資源目錄裡的範本
    res_dir = _resource_dir()
    template_path = os.path.join(res_dir, TEMPLATE_NAME)
    if not os.path.exists(template_path):
        template_path = os.path.join(base_dir, TEMPLATE_NAME)

    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    if args.selftest:
        return run_selftest(base_dir)

    if not HAS_TK:
        print("缺少 tkinter，無法啟動 GUI。")
        return 2
    root = tk.Tk()
    FishingBotApp(root, base_dir, template_path=template_path)
    root.mainloop()
    return 0


def _ensure_std_streams():
    """PyInstaller --windowed（pythonw）下 sys.stdout/stderr 是 None。

    任何 print() 或 traceback 寫入都會因此拋異常，導致程式靜默退出、
    使用者只看到「沒有主視窗」。這裡補上安全的替代流。
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            try:
                setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
            except Exception:
                pass


def _run_with_crash_guard():
    _ensure_std_streams()
    try:
        return main()
    except Exception:
        import traceback
        err = traceback.format_exc()
        # 1) 先把錯誤寫到 exe 旁邊的 log，方便無控制台時排查
        try:
            with open(os.path.join(_app_dir(), "error.log"),
                      "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S\n"))
                fh.write(err + "\n\n")
        except Exception:
            pass
        # 2) 嘗試用 tkinter 彈窗顯示錯誤，若 tk 不可用則印到 stderr
        try:
            import tkinter as _tk
            from tkinter import messagebox as _mb
            _root = _tk.Tk()
            _root.withdraw()
            _mb.showerror("啟動失敗", f"程式啟動時發生未捕獲錯誤：\n\n{err}")
            try:
                _root.destroy()
            except Exception:
                pass
        except Exception:
            try:
                print(err, file=sys.stderr)
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    _ensure_std_streams()
    sys.exit(_run_with_crash_guard())