"""The native close dialog works from the title bar, Alt+F4, and the taskbar."""


def confirm_close(owner, busy: bool, background: int, can_hide: bool, chinese: bool) -> str:
    from System import Action
    from System.Drawing import Size
    from System.Windows.Forms import (AutoSizeMode, Button, DialogResult, FlowDirection, FlowLayoutPanel, Form,
                                      FormBorderStyle, FormStartPosition, Label, Padding)

    choice = "cancel"

    def show() -> None:
        nonlocal choice
        dialog = Form()
        try:
            dialog.Text = "关闭 Familiar" if chinese else "Close Familiar"
            dialog.StartPosition = FormStartPosition.CenterParent
            dialog.FormBorderStyle = FormBorderStyle.FixedDialog
            dialog.ShowInTaskbar = dialog.MinimizeBox = dialog.MaximizeBox = False
            dialog.AutoSize = True
            dialog.AutoSizeMode = AutoSizeMode.GrowAndShrink

            content = FlowLayoutPanel()
            content.AutoSize = True
            content.AutoSizeMode = AutoSizeMode.GrowAndShrink
            content.WrapContents = False
            content.FlowDirection = FlowDirection.TopDown
            content.Padding = Padding(16)
            dialog.Controls.Add(content)

            if busy or background:
                if chinese:
                    message = f"当前有 {int(busy)} 个任务和 {background} 个后台进程。退出会中断这些工作。"
                else:
                    task = "task" if busy else "tasks"
                    process = "process" if background == 1 else "processes"
                    message = (f"{int(busy)} {task} and {background} background {process} active. "
                               "Quitting interrupts this work.")
            else:
                message = "要如何关闭 Familiar？" if chinese else "How would you like to close Familiar?"
            label = Label()
            label.AutoSize = True
            label.MaximumSize = Size(360, 0)
            label.Margin = Padding(3, 3, 3, 14)
            label.Text = message
            content.Controls.Add(label)

            buttons = FlowLayoutPanel()
            buttons.AutoSize = True
            buttons.WrapContents = False
            content.Controls.Add(buttons)

            def button(text: str, result) -> Button:
                control = Button()
                control.AutoSize = True
                control.Text = text
                control.DialogResult = result
                buttons.Controls.Add(control)
                return control

            hide = button("缩到系统托盘" if chinese else "Hide to tray", DialogResult.Yes) if can_hide else None
            quit_app = button("退出 Familiar" if chinese else "Quit Familiar", DialogResult.No)
            cancel = button("取消" if chinese else "Cancel", DialogResult.Cancel)
            default = (hide if hide is not None else cancel) if busy or background else quit_app
            dialog.AcceptButton = default
            dialog.CancelButton = cancel
            dialog.ActiveControl = default
            result = dialog.ShowDialog(owner)
            if result == DialogResult.Yes:
                choice = "tray"
            elif result == DialogResult.No:
                choice = "quit"
        finally:
            dialog.Dispose()

    owner.Invoke(Action(show))
    return choice
