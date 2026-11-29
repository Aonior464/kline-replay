Option Explicit
' ============================================================
'  K线回放 · 一键启动
'  双击本文件即可：自动检测并启动后端 → 等就绪 → 打开页面
'  不需要手动开命令行；后端已在运行时会直接打开页面
' ============================================================

Dim fso, ws, dirPath, logFile, pageUrl, pyExe, cmd, i, ready, alive
Set fso = CreateObject("Scripting.FileSystemObject")
Set ws  = CreateObject("WScript.Shell")

dirPath = fso.GetParentFolderName(WScript.ScriptFullName)
logFile = dirPath & "\backend.log"
pageUrl = "http://127.0.0.1:8000/kline-replay.html"

' ---------- 1. 早退：后端已经在跑，直接开页面 ----------
If BackendAlive() Then
    ws.Run pageUrl, 1, False
    WScript.Quit
End If

' ---------- 2. 找可用的 Python ----------
pyExe = FindPython()
If pyExe = "" Then
    MsgBox "没找到可用的 Python。" & vbCrLf & vbCrLf & _
           "请先安装 Python 3.9+（安装时勾选 Add Python to PATH）：" & vbCrLf & _
           "https://www.python.org/downloads/" & vbCrLf & vbCrLf & _
           "本机也可以使用免安装版：C:\Users\11\python312", vbExclamation, "K线回放"
    WScript.Quit
End If

' ---------- 3. 隐藏启动后端 ----------
cmd = "cmd /c cd /d """ & dirPath & """ && " & pyExe & " backend.py >> """ & logFile & """ 2>&1"
ws.Run cmd, 0, False

' ---------- 4. 等待就绪（最多 40 秒）----------
ready = False
For i = 1 To 80
    WScript.Sleep 500
    If BackendAlive() Then
        ready = True
        Exit For
    End If
Next

If Not ready Then
    MsgBox "后端启动失败：等了 40 秒还没响应。" & vbCrLf & vbCrLf & _
           "请打开日志查看原因：" & vbCrLf & logFile & vbCrLf & vbCrLf & _
           "常见原因：" & vbCrLf & _
           " 1) 依赖没装：在项目目录执行 pip install -r requirements.txt" & vbCrLf & _
           " 2) 8000 端口被别的程序占用" & vbCrLf & _
           " 3) 杀毒软件拦截了 python.exe", vbExclamation, "K线回放"
    WScript.Quit
End If

' ---------- 5. 打开页面 ----------
ws.Run pageUrl, 1, False


' ============================================================
'  函数
' ============================================================

' 后端是否已就绪（请求 /api/health）
Function BackendAlive()
    Dim http
    BackendAlive = False
    On Error Resume Next
    Set http = CreateObject("MSXML2.XMLHTTP.6.0")
    http.Open "GET", "http://127.0.0.1:8000/api/health", False
    http.Send
    If Err.Number = 0 Then
        If http.Status = 200 Then BackendAlive = True
    End If
    Err.Clear
    On Error GoTo 0
End Function

' 依次尝试：免安装版 → py 启动器 → PATH 里的 python
Function FindPython()
    Dim portable
    FindPython = ""

    ' 1) 官方安装器自带的 py 启动器（最通用）
    If PyWorks("py -3") Then
        FindPython = "py -3"
        Exit Function
    End If

    ' 2) PATH 里的 python（注意：Windows 应用商店的假 python 会返回失败）
    If PyWorks("python") Then
        FindPython = "python"
        Exit Function
    End If

    ' 3) 免安装版兜底（本机已有；换机器请改成你自己的路径）
    portable = "C:\Users\11\python312\python.exe"
    If fso.FileExists(portable) Then
        If PyWorks("""" & portable & """") Then
            FindPython = """" & portable & """"
            Exit Function
        End If
    End If
End Function

' 试跑一次并校验真实输出（商店版 python 会返回 0 但什么都不做，不能只看退出码）
Function PyWorks(byExe)
    Dim ex, out
    PyWorks = False
    On Error Resume Next
    Set ex = ws.Exec(byExe & " -c ""import sys;sys.stdout.write('PYOK'+str(sys.version_info[0]))""")
    If Err.Number = 0 Then
        out = ex.StdOut.ReadAll
        If Err.Number = 0 Then
            If InStr(out, "PYOK3") > 0 Then PyWorks = True
        End If
    End If
    Err.Clear
    On Error GoTo 0
End Function
