import time
from pathlib import Path


APPROVAL_SECONDS = 600


def ask_bash_approval(command: str, directory: Path) -> str:
    import tkinter as tk
    from tkinter import ttk

    decision = 'deny'
    window = tk.Tk()
    try:
        window.title('Gemini MCP · Git Bash 审批')
        window.attributes('-topmost', True)
        window.resizable(True, False)

        def finish(choice: str = 'deny') -> None:
            nonlocal decision
            decision = choice
            window.quit()

        content = ttk.Frame(window, padding=16)
        content.pack(fill='both', expand=True)
        ttk.Label(content, text='启动目录').pack(anchor='w')
        ttk.Label(content, text=str(directory), wraplength=565).pack(anchor='w', pady=(0, 10))
        ttk.Label(content, text='待执行命令').pack(anchor='w')

        preview_row = ttk.Frame(content)
        preview_row.pack(fill='x', pady=(4, 12))
        preview = tk.Text(preview_row, width=68, height=7, wrap='char', font=('Consolas', 10))
        scroll = ttk.Scrollbar(preview_row, command=preview.yview)
        preview.configure(yscrollcommand=scroll.set)
        preview.pack(side='left', fill='both', expand=True)
        scroll.pack(side='right', fill='y')
        preview.insert('1.0', command)
        preview.configure(state='disabled')

        ttk.Label(
            content,
            text='命令拥有当前 Windows 用户的权限，可以访问启动目录之外的文件。'
                 '连续授权仅适用于从上方目录启动的命令。',
            wraplength=565,
        ).pack(anchor='w', pady=(0, 12))
        buttons = ttk.Frame(content)
        buttons.pack(anchor='e')
        ttk.Button(buttons, text='仅允许本次', command=lambda: finish('once')).pack(side='left', padx=4)
        ttk.Button(buttons, text='连续允许 10 分钟', command=lambda: finish('window')).pack(side='left', padx=4)
        cancel = ttk.Button(buttons, text='拒绝', command=finish)
        cancel.pack(side='left', padx=4)
        cancel.focus_set()
        window.protocol('WM_DELETE_WINDOW', finish)
        window.bind('<Escape>', lambda _event: finish())
        window.after(25_000, finish)
        window.mainloop()
    finally:
        window.destroy()
    return decision


class BashApproval:
    """Hold one explicit, process-local approval for a starting directory."""

    def __init__(self, *, prompt=ask_bash_approval, clock=time.monotonic):
        self._prompt = prompt
        self._clock = clock
        self._directory: str | None = None
        self._expires_at = 0.0

    def __call__(self, command: str, directory: Path) -> bool:
        if str(directory) == self._directory and self._clock() < self._expires_at:
            return True
        decision = self._prompt(command, directory)
        if decision == 'window':
            self._directory = str(directory)
            self._expires_at = self._clock() + APPROVAL_SECONDS
        return decision in ('once', 'window')
