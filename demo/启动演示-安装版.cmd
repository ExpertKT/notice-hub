@echo off
rem 群务台 · 比赛演示版：起一个只读演示实例，端口 8899，不碰已经装好的 8766。
setlocal
cd /d "%~dp0"
set NOTICEHUB_DATA_DIR=%~dp0demo-data
set NOTICEHUB_LOG_DIR=%~dp0demo-data\logs
set NOTICEHUB_AGENT_SHELL=1
set NOTICEHUB_WEB=1
set NOTICEHUB_WEB_PORT=8899
set NOTICEHUB_WEB_TOKEN=demo
rem 演示版是 1.1.0-beta.19，线上正式版 1.1.0 比它新：开着更新检查会立刻挂「有新版本」横幅
rem 并自动下好包，点一下就把比赛版换成不含智能体的正式版。关掉通道，不提示也不下载。
set NOTICEHUB_UPDATE_CHANNEL=off
set PYTHONUTF8=1
if not exist "%~dp0demo-data\digest.sqlite3" (
  echo 正在铺演示数据……
  robocopy "%~dp0demo-seed" "%~dp0demo-data" /E /NFL /NDL /NJH /NJS /NP >nul
)
rem 有 llm.key 就走云端接口，没有就用固定说法。
if exist "%~dp0llm.key" for /f "usebackq delims=" %%i in ("%~dp0llm.key") do if not defined LLMKEY set LLMKEY=%%i
if defined LLMKEY (
  if not defined NOTICEHUB_LLM_BACKEND set NOTICEHUB_LLM_BACKEND=openai
  if not defined NOTICEHUB_LLM_ENDPOINT set NOTICEHUB_LLM_ENDPOINT=https://api.deepseek.com/chat/completions
  if not defined NOTICEHUB_LLM_MODEL set NOTICEHUB_LLM_MODEL=deepseek-flash
  if not defined NOTICEHUB_VL_MODEL set NOTICEHUB_VL_MODEL=deepseek-flash
  if not defined NOTICEHUB_LLM_API_KEY set NOTICEHUB_LLM_API_KEY=%LLMKEY%
  echo 模型：云端接口，一句三到五秒。
) else (
  set NOTICEHUB_LLM_BACKEND=auto
  echo 没找到 llm.key，对话用固定说法；想要真对话把钥匙写进同目录 llm.key
)
rem 底图 key：同目录 map.keys 里三行（amap_key / amap_secret / baidu_ak），
rem 有它高德和百度两档能切能画；没有就只有自绘和 OSM，不报错。
if exist "%~dp0map.keys" for /f "usebackq tokens=1* delims==" %%a in ("%~dp0map.keys") do (
  if /i "%%a"=="amap_key" set NOTICEHUB_AMAP_JS_KEY=%%b
  if /i "%%a"=="amap_secret" set NOTICEHUB_AMAP_JS_SECURITY_CODE=%%b
  if /i "%%a"=="baidu_ak" set NOTICEHUB_BAIDU_JS_AK=%%b
)
rem 演示数据的日期是打包那天写死的：换一天打开，今天那几条就成了逾期。
rem 起服务前把日期整体挪到今天（只改日期，不动内容；同一天重复跑不叠加）。
"%~dp0noticehub.exe" shift-demo >nul 2>&1
start "" "%~dp0noticehub.exe" run
echo 正在等页面起来……
curl -s -o nul --retry 20 --retry-connrefused --retry-delay 1 "http://127.0.0.1:8899/api/health?token=demo"
start "" "http://127.0.0.1:8899/?token=demo&demo=1&nowiz=1"
echo.
echo 浏览器没自己开就打这个地址：http://127.0.0.1:8899/?token=demo^&demo=1^&nowiz=1
echo 想要真的对话：把一把 key 写进同目录的 llm.key（一行），再双击一次本文件。
echo 想回到初始状态：先退出托盘上的群务台，再删掉 demo-data 文件夹。
pause
endlocal
