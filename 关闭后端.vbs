Option Explicit
' ============================================================
'  K线回放 · 关闭后端
'  双击即可停掉后台的 backend.py（无窗口，不会残留 python 进程）
' ============================================================

Dim ws, fso, wmi, procs, p, killed, out, lines, ln, pidStr

Set ws  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
killed = 0

' ---------- 方式一：按命令行找 backend.py 进程 ----------
On Error Resume Next
Set wmi = GetObject("winmgmts:{impersonationLevel=impersonate}!\\.\root\cimv2")
If Err.Number = 0 Then
    Set procs = wmi.ExecQuery("SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='python.exe' OR Name='pythonw.exe'")
    For Each p In procs
        If Not IsNull(p.CommandLine) Then
            If InStr(LCase(p.CommandLine), "backend.py") > 0 Then
                ws.Run "taskkill /PID " & p.ProcessId & " /T /F", 0, True
                killed = killed + 1
            End If
        End If
    Next
End If
Err.Clear
On Error GoTo 0

' ---------- 方式二（兜底）：占用 8000 端口的进程 ----------
If killed = 0 Then
    On Error Resume Next
    Set out = ws.Exec("cmd /c netstat -ano -p tcp | findstr LISTENING | findstr :8000")
    lines = out.StdOut.ReadAll
    Err.Clear
    On Error GoTo 0
    If Len(Trim(lines)) > 0 Then
        For Each ln In Split(lines, vbCrLf)
            pidStr = Trim(ln)
            If Len(pidStr) > 0 Then
                pidStr = Mid(pidStr, InStrRev(pidStr, " ") + 1)
                If IsNumeric(pidStr) Then
                    ws.Run "taskkill /PID " & pidStr & " /T /F", 0, True
                    killed = killed + 1
                End If
            End If
        Next
    End If
End If

' ---------- 提示（自动消失，不用点确定）----------
If killed > 0 Then
    ws.Popup "已关闭后端" & vbCrLf & vbCrLf & "浏览器页面可以继续看历史数据，" & vbCrLf & "但搜索/估值需要重新启动后端。", 2, "K线回放", 64
Else
    ws.Popup "后端当前没有在运行。", 2, "K线回放", 48
End If
