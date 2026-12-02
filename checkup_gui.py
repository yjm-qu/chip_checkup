# -*- coding: utf-8 -*-
"""
checkup_gui.py —— 芯片体检图形界面（极简版）
====================================================================
窗口 = API key 输入栏 + 芯片下拉（1/2/3 号）+ 开始体检单按钮 + 进度条。
点按钮：key 为空则弹窗拦截；否则后台线程跑 chip_checkup.run_full
（构建探针→分批提交→云端等待→取回判定出图）。
成功 → 弹窗（✅/🟡/❌ + 机时秒）并自动打开健康图 PNG，三件套落在本程序所在文件夹。
报错 → 三层弹窗（人话结论 / 建议动作 / 技术详情），错误全文落盘 error_时间戳.log。
"收上次结果"按钮 = 收档：中途关窗/断网后，凭 pending_checkup.json 把云端已完成的
结果取回来出图出表（不重新提交、不重复烧机时）；收取成功后档案自动改名归档，
"开始体检"的拦截随之解除。
"""
import os
import sys
import time
import traceback
import threading
import queue

if getattr(sys, 'frozen', False):    # exe 模式：三件套落 exe 所在文件夹
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)

import tkinter as tk
from tkinter import ttk, messagebox

import yaml

import chip_checkup as cc

CONFIG_PATH = os.path.expanduser('~/.uniqc/config.yaml')


def ensure_uniqc_config(key):
    """把用户输入的 key 写入本人电脑的 uniqc 配置（exe 本体不含任何 key）。
    uniqc 只认 ~/.uniqc/config.yaml 的 token，不吃环境变量——打包版必须落盘。"""
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding='utf-8') as f:
                cfg = yaml.safe_load(f) or {}
        except OSError:
            cfg = {}
    prof = cfg.setdefault('default', {})
    orig = prof.setdefault('originq', {})
    if orig.get('token') != key:
        orig['token'] = key
        orig.setdefault('task_group_size', 200)
        cfg.setdefault('config_version', 1)
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, default_flow_style=False)


def classify_error(exc_text):
    """把异常归类成（人话结论，建议动作）。匹配按顺序，命中即返回。"""
    if 'pending' in exc_text and '尚未收档' in exc_text:
        return ('上次任务还没收档', '为防重复烧机时，请先联系开发者收档，'
                '或确认上次任务已作废后删除本文件夹里的 pending_checkup.json 再跑')
    if 'value is not array' in exc_text:
        # 平台对无效 token 的响应无法解析（假 key/旧 key 实测签名错误）
        return ('API key 无效或未生效', '检查 key 是否复制完整（整串，无空格换行），'
                '并确认该 key 有 WK_C180 使用权限')
    if any(k in exc_text for k in ('401', 'Unauthorized', 'api_key', 'API key',
                                   'auth', 'token', 'invalid key')):
        return ('API key 无效或未生效', '检查 key 是否复制完整（整串，无空格换行），'
                '并确认该 key 有 WK_C180 使用权限')
    if any(k in exc_text for k in ('SX', 'CZ', '预检', '合并')):
        return ('编译器改变了线路（如合并量子门）', '这是平台侧行为变化，勿重试，'
                '请把 error 日志发给开发者')
    if any(k in exc_text for k in ('timeout', 'timed out', 'Timeout', '超时')):
        return ('取结果超时', '线路可能仍在云端执行、结果不会丢；'
                '请勿立即重跑（会重复烧机时），等半小时后联系开发者收档')
    if any(k in exc_text for k in ('Connection', 'connect', 'network', 'Network',
                                   '代理', 'proxy', 'Max retries')):
        return ('网络不通', '检查本机网络/代理设置；公司内网可能需要管理员放行')
    if 'find_backend' in exc_text or 'backend' in exc_text:
        return ('芯片后端名无法解析', '确认所选芯片编号正确且平台在线；'
                '问题持续请把 error 日志发给开发者')
    return ('运行出错', '请把 error 日志发给开发者，勿盲目重试')


class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.running = False
        root.title('WK_C180 芯片体检')
        root.geometry('560x300')
        root.resizable(False, False)

        f1 = tk.Frame(root); f1.pack(fill='x', padx=16, pady=(16, 6))
        tk.Label(f1, text='API key:', width=9, anchor='e').pack(side='left')
        self.key_var = tk.StringVar()
        self.key_entry = tk.Entry(f1, textvariable=self.key_var, show='*', width=44)
        self.key_entry.pack(side='left', fill='x', expand=True)

        f2 = tk.Frame(root); f2.pack(fill='x', padx=16, pady=6)
        tk.Label(f2, text='芯片:', width=9, anchor='e').pack(side='left')
        self.chip_var = tk.StringVar(value='WK_C180_1')
        self.chip_box = ttk.Combobox(f2, textvariable=self.chip_var,
                                     values=list(cc.CHIPS), state='readonly', width=14)
        self.chip_box.pack(side='left')

        f3 = tk.Frame(root); f3.pack(pady=10)
        self.btn = tk.Button(f3, text='开始体检', width=18, height=2,
                             command=self.on_start)
        self.btn.pack()
        # "收上次结果"平时隐藏；点"开始体检"发现有未收档任务时才亮出（见 on_start）
        self.btn_fetch = tk.Button(f3, text='收上次结果', width=14, height=2,
                                   command=self.on_fetch)

        f4 = tk.Frame(root); f4.pack(fill='x', padx=16, pady=6)
        self.bar = ttk.Progressbar(f4, length=430, maximum=100, value=0)
        self.bar.pack()
        self.stage_var = tk.StringVar(value='填好 API key，选芯片，点"开始体检"')
        tk.Label(f4, textvariable=self.stage_var, anchor='w',
                 fg='#555', font=('Microsoft YaHei', 9)).pack(fill='x', pady=(4, 0))

        self.result_var = tk.StringVar(value='')
        tk.Label(root, textvariable=self.result_var, anchor='w', fg='#0a5',
                 font=('Microsoft YaHei', 9), wraplength=520, justify='left'
                 ).pack(fill='x', padx=16, pady=6)

        root.protocol('WM_DELETE_WINDOW', self.on_close)
        root.after(200, self.poll)
        if os.path.exists('pending_checkup.json'):
            self.result_var.set('⚠ 检测到上次未收档任务（pending_checkup.json）——'
                                '点"开始体检"后会亮出"收上次结果"按钮')
        # 防钳制：正常状态下尺寸不是 560×300 就重申——
        # 焊死 Tk 固定尺寸窗口在 Windows 上最小化/还原后几何记忆损坏的毛病
        root.bind('<Configure>', self._on_config)

    def _on_config(self, event):
        if event.widget is self.root and self.root.state() == 'normal' \
                and (event.width, event.height) != (560, 300):
            self.root.geometry('560x300')

    # ---------- 事件 ----------
    def _need_key(self):
        key = self.key_var.get().strip()
        if not key:
            messagebox.showwarning('缺 API key', '请先输入 API key（谁填 key 烧谁的机时）')
            return None
        return key

    def on_start(self):
        if self.running:
            return
        key = self._need_key()
        if key is None:
            return
        if os.path.exists('pending_checkup.json'):
            # 有未收档任务：不放行新体检（防重复烧机时），亮出"收上次结果"按钮
            if not self.btn_fetch.winfo_ismapped():
                self.btn_fetch.pack(side='left', padx=(12, 0))
            messagebox.showwarning(
                '上次任务未收档',
                '上次提交的探针结果还没收取（pending_checkup.json 存在）。\n\n'
                '已亮出"收上次结果"按钮：点击收取，云端跑完会自动等，等待免费。\n'
                '新体检在收档完成前不放行，防重复提交烧机时。')
            return
        self.running = True
        self.btn.config(state='disabled')
        self.btn_fetch.config(state='disabled')
        self.bar.config(value=0)
        os.environ['ORIGINQ_API_KEY'] = key
        ensure_uniqc_config(key)
        threading.Thread(target=self.worker,
                         args=(self.chip_var.get(),), daemon=True).start()

    def on_fetch(self):
        if self.running:
            return
        key = self._need_key()
        if key is None:
            return
        if not os.path.exists('pending_checkup.json'):
            messagebox.showinfo('没有待收任务',
                                '本文件夹没有 pending_checkup.json（任务档案），'
                                '没有需要收取的结果。')
            return
        self.running = True
        self.btn.config(state='disabled')
        self.btn_fetch.config(state='disabled')
        self.bar.config(value=0)
        os.environ['ORIGINQ_API_KEY'] = key
        ensure_uniqc_config(key)
        threading.Thread(target=self.worker_fetch, daemon=True).start()

    def worker_fetch(self):
        try:
            res = cc.fetch(progress=lambda s: self.q.put(s))
            self.q.put(('__DONE__', res))
        except Exception as e:
            tb = traceback.format_exc()
            self.q.put(('__ERR__', str(e), tb, '收档'))

    def worker(self, chip):
        try:
            res = cc.run_full(chip, progress=lambda s: self.q.put(s))
            self.q.put(('__DONE__', res))
        except Exception as e:
            tb = traceback.format_exc()
            self.q.put(('__ERR__', str(e), tb, chip))

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if isinstance(msg, str):
                    self.stage_var.set(msg)
                    if msg.startswith('提交探针'):
                        try:
                            done = int(msg.split()[1].split('/')[0])
                            total = int(msg.split()[1].split('/')[1])
                            self.bar.config(maximum=total, value=done)
                        except (ValueError, IndexError):
                            pass
                elif msg[0] == '__DONE__':
                    self.done(msg[1])
                elif msg[0] == '__ERR__':
                    self.failed(msg[1], msg[2], msg[3])
        except queue.Empty:
            pass
        self.root.after(200, self.poll)

    def done(self, res):
        self.running = False
        self.btn.config(state='normal')
        self.btn_fetch.pack_forget()      # 收档完成，拦截解除，隐藏收档按钮
        self.bar.config(value=self.bar['maximum'])
        self.stage_var.set('体检完成')
        self.result_var.set(f'健康图: {res["png"]}\n明细表: {res["csv"]}')
        if res['failed_batches']:
            messagebox.showwarning('部分批次失败',
                                   f'体检完成，但有 {len(res["failed_batches"])} 批失败被剔除：\n'
                                   f'{res["failed_batches"]}\n'
                                   f'成功部分已照常出结果（✅{res["ok"]} 🟡{res["mid"]} ❌{res["bad"]}）。\n'
                                   '缺失对象的明细请结合日志判断。')
        else:
            if res['qpu'] > 0:
                qpu_line = f'机时 {res["qpu"]:.1f} 秒（计费口径，全分片求和）'
            else:
                qpu_line = '机时：平台结算中（约几分钟，稍后可重查）'
            messagebox.showinfo(
                '体检完成',
                f'共 {res["n"]} 项：✅ {res["ok"]} ｜ 🟡 {res["mid"]} ｜ ❌ {res["bad"]}\n'
                f'{qpu_line}\n\n'
                f'健康图与明细表已保存在本程序所在文件夹')
        try:
            if sys.platform == 'win32':
                os.startfile(res['png'])
            else:
                os.system(f'xdg-open "{res["png"]}" &')
        except OSError:
            pass

    def failed(self, msg, tb, chip):
        self.running = False
        self.btn.config(state='normal')
        if self.btn_fetch.winfo_ismapped():
            self.btn_fetch.config(state='normal')
        self.stage_var.set('出错，已中止')
        log = os.path.abspath(f'error_{time.strftime("%Y%m%d_%H%M%S")}.log')
        with open(log, 'w', encoding='utf-8') as f:
            f.write(f'time: {time.strftime("%F %T")}\nchip: {chip}\n\n{tb}')
        head, advice = classify_error(msg + tb)
        self.show_error_popup(head, advice, tb, log)

    def show_error_popup(self, head, advice, tb, log):
        w = tk.Toplevel(self.root)
        w.title('体检出错')
        w.geometry('620x380')
        w.grab_set()
        tk.Label(w, text=f'问题：{head}', fg='#c00', font=('Microsoft YaHei', 12, 'bold')
                 ).pack(anchor='w', padx=14, pady=(14, 4))
        tk.Label(w, text=f'建议：{advice}', fg='#333', wraplength=580,
                 justify='left', font=('Microsoft YaHei', 10)
                 ).pack(anchor='w', padx=14, pady=4)
        tk.Label(w, text='技术详情（可直接全选复制）：', fg='#888'
                 ).pack(anchor='w', padx=14, pady=(6, 2))
        txt = tk.Text(w, height=12, wrap='char')
        txt.pack(fill='both', expand=True, padx=14)
        txt.insert('1.0', tb)
        tk.Label(w, text=f'错误全文已保存: {log}', fg='#888', wraplength=580
                 ).pack(anchor='w', padx=14, pady=4)
        tk.Button(w, text='关闭', width=12, command=w.destroy).pack(pady=8)

    def on_close(self):
        if self.running:
            keep = messagebox.askyesno(
                '任务进行中', '任务可能已提交到云端（结果不会丢）。\n'
                '关窗后重新打开点"开始体检"会重新提交、重复烧机时！\n'
                '确定要关闭吗？')
            if not keep:
                return
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
