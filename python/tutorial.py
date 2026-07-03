import tkinter as tk

class TkTutorial:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Label State Tutorial")
        self.root.geometry("520x320")

        tk.Label(self.root, text="tk.Label 상태 설정 튜토리얼", font=("맑은 고딕", 12, "bold")).pack(pady=(14, 8))

        guide = (
            "1) 아래 버튼으로 state를 normal / active / disabled 로 바꿉니다.\n"
            "2) active 상태: activebackground, activeforeground 적용\n"
            "3) disabled 상태: disabledforeground 적용"
        )
        tk.Label(self.root, text=guide, justify="left").pack(pady=(0, 10))

        self.demo_label = tk.Label(
            self.root,
            text="상태 미리보기 라벨",
            width=22,
            height=3,
            relief="solid",
            bd=1,
            bg="#ECECEC",
            fg="#101010",
            state="normal",
            activebackground="#1E90FF",
            activeforeground="#FFFFFF",
            disabledforeground="#888888",
        )
        self.demo_label.pack(pady=(0, 12))

        controls = tk.Frame(self.root)
        controls.pack(pady=4)

        tk.Button(controls, text="normal", width=10, command=lambda: self._set_state("normal")).grid(row=0, column=0, padx=4)
        tk.Button(controls, text="active", width=10, command=lambda: self._set_state("active")).grid(row=0, column=1, padx=4)
        tk.Button(controls, text="disabled", width=10, command=lambda: self._set_state("disabled")).grid(row=0, column=2, padx=4)

        self.state_text = tk.StringVar(value="현재 state: normal")
        tk.Label(self.root, textvariable=self.state_text, fg="navy").pack(pady=(10, 0))

        info = (
            "옵션 요약\n"
            "- state: normal / active / disabled\n"
            "- activebackground: active 상태 배경색\n"
            "- activeforeground: active 상태 글자색\n"
            "- disabledforeground: disabled 상태 글자색"
        )
        tk.Label(self.root, text=info, justify="left").pack(pady=(10, 0))

    def _set_state(self, state_value):
        self.demo_label.configure(state=state_value)
        self.state_text.set(f"현재 state: {state_value}")

    def run(self):
        self.root.mainloop()

if __name__ == "__main__":
    tutorial = TkTutorial()
    tutorial.run()
