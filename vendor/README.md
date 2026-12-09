# vendor/

发行包里随带的第三方二进制。目前只有一个文件。

## NapCat.Shell.zip

- 版本：`v4.18.42`（`noticehub/qq/napcat_admin.py:45 NAPCAT_VERSION`）
- 大小：35,967,555 B
- sha256：`02e5ff0f79916c1e04c81c1b4590056406fb4293f1f1300c955e71fd08b2829d`
- 来源：`https://github.com/XingYunStar/NapCatQQ/releases/download/v4.18.42/NapCat.Shell.zip`
  （取包时是经社区留档镜像下载的；解包后 `napcat.mjs` 自报 4.18.42，与文件名一致）
- 许可：`Limited Redistribution License for NapCat`（Copyright © 2024 Mlikiowa；非 MIT/GPL/AGPL，再分发须附许可全文并清晰标注来源与版权信息，禁止商用；详见仓库根目录 `LICENSE-NAPCAT` 与 `NOTICE`，包内第三方 npm 依赖各自许可见压缩包 `node_modules/`）

### 它解决什么

`noticehub/qq/napcat_admin.py` 的 `install()` 在联网下载之前先调 `bundled_package()`
（`:746`），按顺序找三处：

1. `RUNTIME_ROOT/vendor/NapCat.Shell.zip` —— 冻结态就等于 **exe 所在目录**，也就是发行包安装根；
2. `sys._MEIPASS/vendor/NapCat.Shell.zip`；
3. 开发态的仓库根 `vendor/NapCat.Shell.zip`（就是本文件旁边这个）。

命中就把它当 `archive_path` 交给后面那条校验链，**内置身份不豁免任何一步**：`_expected_package_sha256()`
（`:173`）读取 `NAPCAT_KNOWN_SHA256`（`:51–53`）里 `"v4.18.42"` 钉死的哈希（`:52`），对不上照样拒绝解包。所以用户第一次点「一键接入」
不用等 36 MB 的下载，断网也能装；包缺失或校验不过，才退回联网下载。

### 怎么更新

1. 从官方 release 下新的 `NapCat.Shell.zip`，**先核对上游公布的哈希**，再解包确认 `napcat.mjs`
   自报的版本号与文件名一致；
2. 替换本目录下的文件；
3. 改 `noticehub/qq/napcat_admin.py` 的 `NAPCAT_VERSION`（`:45`）、`NAPCAT_SHELL_ZIP_URL`（`:36`）
   和 `NAPCAT_KNOWN_SHA256`（`:51–53`）（同一份哈希与 `NOTICE`、`vendor/README.md` 口径要一致）；
4. 同步 `docs/wiki/faq.md`、`docs/wiki/changelog.md` 里提到的版本号；
5. 重打包（`packaging/build.ps1` 会把这个文件复制到安装根的 `vendor/` 下）。

### 注意

- 这里只放发行包需要随包的二进制，其它东西（临时脚本、备份、抓包结果）不要往这个目录丢。
- 文件约 36 MB，主仓的 `packaging/QQ-Notice-Hub.zip` 加进它之后体积会涨到 80 MB 以上，
  发行公告里要提前说明，别让用户以为下载卡住了。
