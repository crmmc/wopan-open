<div align="center">

# OpenWoPan

**中国联通云盘非官方桌面客户端 | 文件管理 · 多线程传输 · Fluent Design**

<div>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/PySide6-Fluent%20Design-41CD52?logo=qt&logoColor=white" alt="PySide6">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey" alt="Platform">
  <img src="https://img.shields.io/badge/package-uv-DE5FE9" alt="uv">
</div>

<br>

<img src="./doc/screenshots/main.png" width="760">

<sub>文件管理 · 文件夹树 · 面包屑导航 · 云盘空间</sub>

</div>

---

OpenWoPan 是面向中国联通云盘的开源桌面客户端。项目使用 PySide6 + PySide6-Fluent-Widgets 构建桌面界面，通过用户授权后的网页登录态访问与官方 Windows 客户端对齐的联通云盘接口，提供文件管理、上传下载、传输中心和本地传输策略配置。

## 特性亮点

| 特性 | 说明 |
|:---|:---|
| 文件管理 | 浏览根目录和子目录，支持新建文件夹、重命名、移动、删除 |
| 上传下载 | 支持文件上传、文件下载、自动下载到指定目录和重名文件避让 |
| 文件夹与批量上传 | 整个文件夹上传、多选与拖拽批量上传，支持全盘文件搜索 |
| 回收站 | 回收站浏览、恢复、彻底删除、清空，保留期一目了然 |
| 排序与过滤 | 文件、回收站、传输三页均支持列头排序，文件类型过滤与回收站名称过滤 |
| 多线程传输 | 下载/上传线程数、并发任务数、分片大小和重试次数可配置 |
| 断点续传 | 下载任务支持暂停、继续、取消、失败记录和续传状态展示 |
| 传输可靠性 | 上传任务重启后恢复为"已暂停"可手动继续；下载分片带完整性校验；传输记录 30 天自动清理 |
| 传输中心 | 上传/下载任务分 tab 展示，显示进度、速度、状态和批量操作 |
| 安全边界 | Cookie 经机器绑定密钥加密保存在本地 SQLite 凭据库，不写入普通配置文件 |
| Fluent Design | 基于 PySide6-Fluent-Widgets，界面风格对齐现代桌面应用 |
| 工程化 | pytest、ruff、mypy 覆盖核心流程和边界行为 |

## 界面展示

### 传输管理

<img src="./doc/screenshots/transfer.png" width="800">

> 任务进度 · 实时速度 · 暂停/继续/取消 · 状态筛选 · 批量删除

### 设置

<img src="./doc/screenshots/settings.png" width="800">

> 下载目录 · 上传/下载线程数 · 并发任务数 · 分片大小 · 重试次数

## 安装

### 从源码运行

需要 [Python 3.12+](https://www.python.org/downloads/) 和 [uv](https://github.com/astral-sh/uv)。

```bash
git clone https://github.com/crmmc/OpenWoPan.git
cd OpenWoPan
uv sync
uv run openwopan
```

### Linux 使用说明

Ubuntu/Debian 需要安装 xcb 平台插件依赖：

```bash
sudo apt install libxcb-cursor0
```

Wayland 桌面会话下程序默认使用 XWayland（`QT_QPA_PLATFORM=xcb`），避免 Qt WebEngine 在原生 Wayland 下出现登录页空白。如需强制原生 Wayland，显式设置平台后启动：

```bash
QT_QPA_PLATFORM=wayland uv run openwopan
```

### 开发命令

有 GNU Make 时用 `make`（见 `Makefile`，`make help` 列出全部目标）：

```bash
make dev     # 源码启动，DEBUG 日志
make test    # 全部测试
make lint    # ruff + mypy
make check   # lint + test，提交前跑这个
make smoke   # 冒烟启动，初始化完依赖立刻退出
```

没有 make 时，以下命令完全等价：

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src
OPENWOPAN_LOG_LEVEL=DEBUG uv run openwopan
OPENWOPAN_SMOKE_TEST=1 uv run openwopan
```

`OPENWOPAN_LOG_LEVEL`（DEBUG/INFO/WARNING/ERROR/CRITICAL）只覆盖当前进程的日志级别，不会写回
本地 SQLite 设置存储；取值非法时忽略并沿用配置里的级别。

## 技术栈

| 组件 | 技术 |
|:---|:---|
| GUI 框架 | PySide6 + PySide6-Fluent-Widgets |
| HTTP 客户端 | httpx |
| 凭据存储 | 加密 SQLite（机器绑定密钥） |
| 本地配置 | SQLite（本地存储） |
| 包管理 | uv |
| 质量保证 | pytest + ruff + mypy |

## 项目边界

- 本项目不是中国联通或联通云盘官方客户端。
- 本项目不包含 OpenList 源码，OpenList 仅作为接口事实参考来源。
- 本项目不模拟账号密码登录，优先使用官方网页登录页获取用户授权后的 Cookie。
- Cookie、token、真实下载 URL、签名 URL 不应出现在 README、日志、截图或普通配置文件中。

## 许可证

[MIT](./LICENSE)

## 免责声明

本项目为个人学习与技术研究目的开发，与中国联通、联通云盘官方无任何关联。使用本软件即表示您已知晓并同意以下内容：

- 本软件按「现状」提供，不提供任何明示或暗示的保证。
- 开发者不对因使用本软件导致的任何直接或间接损失承担责任，包括但不限于数据丢失、账号异常、服务中断等。
- 使用者应自行承担使用本软件的全部风险，并遵守联通云盘用户协议及相关法律法规。
- 请勿将本软件用于违反服务条款或法律法规的用途。

---

<div align="center">
由 OpenWoPan contributors 维护
</div>
