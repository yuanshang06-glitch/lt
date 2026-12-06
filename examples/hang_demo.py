"""模拟子进程挂起（合成，不需要 UE）。

外层脚本同步启动"假 UE"，没有设超时；
假 UE 在回调里报错，回调已经先注销了自己，清理和退出写在报错位置之后，
于是编辑器一直开着，外层也就一直等。

不加保护直接跑会一直卡住（Ctrl-C 退出）：
    python examples/hang_demo.py
用 lt 跑，20 秒后自动结束整棵进程树并写回执：
    python lt.py run --timeout 20s --idle-timeout 8s --name hang-demo -- python examples/hang_demo.py
"""
import subprocess
import sys
import time

FAKE_UE = r'''
import sys, time
print("[fake-ue] 编辑器启动", flush=True)
callbacks = []
def tick():
    callbacks.remove(tick)            # 先注销自己
    print("[fake-ue] 写入灯光属性 ...", flush=True)
    lc = object()
    lc.b_channel0                     # 属性不存在 -> AttributeError
    print("[fake-ue] 清理并退出", flush=True)   # 永远到不了
    sys.exit(0)
callbacks.append(tick)
while True:                           # 编辑器主循环：回调报错不会让编辑器退出
    for cb in list(callbacks):
        try:
            cb()
        except Exception as e:
            print("[fake-ue] LogPython: Error: %r" % e, flush=True)
    time.sleep(0.5)
'''

if __name__ == "__main__":
    print("[outer] 启动 UE 诊断（不设超时）", flush=True)
    subprocess.run([sys.executable, "-c", FAKE_UE], check=False)  # 和原脚本一样没有 timeout
    print("[outer] 诊断结束", flush=True)
