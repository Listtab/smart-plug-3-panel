"""桌面窗口版入口：用 WebView2 窗口显示 HTML 面板（Windows 10/11 自带 Edge 内核）。"""
import threading
import time
import webbrowser

import plug_monitor as pm


def main():
    srv, port = pm.start_server()
    if srv is None:
        # 端口全被占用等情况（窗口版没有控制台，用弹窗提示）
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0,
                "面板启动失败：8765~8775 端口都被占用。\n请先关闭旧的面板窗口后重试。",
                "智能插座3面板",
                0x30,
            )
        except Exception:
            pass
        return

    url = f"http://127.0.0.1:{port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        import webview
        webview.create_window(
            "小米智能插座3", url,
            width=980, height=960, min_size=(720, 600),
            background_color="#f5f6f8",
        )
        webview.start()  # 阻塞直到窗口关闭
    except Exception:
        # WebView 不可用时退回默认浏览器
        webbrowser.open(url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    finally:
        # 关窗时确保结束扫码登录子进程，避免残留
        try:
            pm.kill_login()
        except Exception:
            pass


if __name__ == "__main__":
    main()
