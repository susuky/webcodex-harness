# Windows 背景操作

只在有桌面觀察、桌面控制與執行權限的 Windows 環境安裝。透過 WebCodex 的 plugins_list 找到 window-tools，接著用 plugin_tools 和 plugin_call 指定下列伺服器。

## 操作本機視窗

使用 window。先呼叫 window_observe，action 設為 windows，取得目標 window_id。用 tree 或 find 讀取控制項，以 window_image 擷取單一視窗。window_control 只對標示 background_action 的控制項執行對應動作。若應用程式不支援，保留使用者目前的焦點，不自動改用共用滑鼠。

## 使用獨立 Windows 桌面

使用 isolated。desktop_start 啟動離線、暫時的 QEMU 系統快照。用 desktop_screen 查看開機狀態與畫面尺寸。desktop_key 傳送單組快捷鍵，desktop_keys 可依序輸入多組。desktop_strokes 接收多條折線，每條路徑只有一點即為單擊，所有座標均為虛擬桌面像素。

如需保留檔案，呼叫 desktop_export_drive，將檔案另存到 WEBCODEX 隨身碟根目錄。容量 32 MiB。等應用程式完成寫入後呼叫 desktop_close，從回傳的主機路徑取回檔案。系統碟變更不保留。停止使用時關閉桌面並斷開提供者。

## 安裝變數

- WEBCODEX_PYTHON 是安裝 WebCodex 和 Windows 桌面相依套件的 Python 路徑。
- WEBCODEX_VM_ROOT 內需有 qemu/qemu-system-x86_64.exe、qemu/share 和可用的 Win11-PinLens.qcow2。隔離模式使用 WHPX、3 個虛擬核心與 4 GiB 記憶體。
- WEBCODEX_FAT_LIB 指向獨立安裝 pyfatfs==1.1.0 與 setuptools<81 的目錄，供 USB 匯出使用。
