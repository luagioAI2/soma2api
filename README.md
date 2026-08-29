# Soma2API

将多个上游服务封装为 **OpenAI Chat Completions 兼容接口**，并提供多用户管理台、API Key、上游凭证隔离与自动轮换。当前支持 **CodeBuddy** 与 **FreeBuff** 两个上游供应商。

## 引用来源

本项目基于以下仓库进行二次开发：

- 桌面版基础：[qiuchengcai/codebuddy2api-desktop](https://github.com/qiuchengcai/codebuddy2api-desktop.git)
- 上游 CodeBuddy 协议实现：[IceeAn/codebuddy2api](https://github.com/IceeAn/codebuddy2api)（原 [xueyue33/codebuddy2api](https://github.com/xueyue33/codebuddy2api) 的活跃维护 fork）

FreeBuff 供应商支持参考了以下开源实现：

- [NetroIndonesia/freebuff2api](https://github.com/NetroIndonesia/freebuff2api.git)
- [pingmike2/freebuff2api-wokers](https://github.com/pingmike2/freebuff2api-wokers.git)
- [XxxXTeam/freebuff2api](https://github.com/XxxXTeam/freebuff2api.git)
- [nyvoradev/freebuff2apiNew](https://github.com/nyvoradev/freebuff2apiNew.git)

## 本仓库新增内容

- 🔌 **多供应商支持**：除内置 CodeBuddy 外新增 FreeBuff 上游，可在管理台手动添加凭证时选择供应商；凭证池按供应商分组展示，统计记录每条请求的供应商；
- 🔀 **供应商优先级与轮换**：`CODEBUDDY_SUPPLIER_PRIORITY` 控制供应商顺序，同一供应商内多凭证轮询，某供应商缺少请求模型时自动回退到下一供应商；
- 🐛 **Windows 兼容修复**：修复上游在 Windows 上无法启动的问题（`os.open` 目录 / `fchmod` / 目录 fsync 的平台守卫），见提交 `fix: 修复 Windows 上启动失败`；
- 🕐 **会话延长**：管理台登录会话有效期 7 天 → 365 天（滑动续期），一次登录长期有效；
- ⏰ **时区修复**：补充 `tzdata` 依赖，修复 Windows 上统计页 IANA 时区（如 `Asia/Shanghai`）解析失败；
- 🖥️ **Windows 桌面版**（`desktop/`）：Tauri 2 外壳 + 托盘常驻 + 内嵌管理台 + 后端进程托管 + 首次运行引导 + 系统浏览器 OAuth，后端以 PyInstaller 打包，产出便携版（见 `desktop/README.md`）；
- 📄 `DEV_GUIDE.md`：本机开发环境与踩坑记录。

## 供应商配置

在管理台「手动添加」处选择供应商后填入 Bearer Token 即可。相关环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CODEBUDDY_SUPPLIER_PRIORITY` | `codebuddy,freebuff` | 供应商优先顺序，逗号分隔 |
| `FREEBUFF_API_BASE_URL` | `https://www.codebuff.com` | FreeBuff 上游地址 |
| `CODEBUDDY_UPSTREAM_TIMEOUT_SECONDS` | `120` | 上游请求超时秒数 |

FreeBuff 凭证不使用 CodeBuddy 的签到、账号切换与额度探测方式，管理台会自动隐藏这些操作。

## 快速开始（命令行方式）

```powershell
python -m venv venv
venv\Scripts\pip install -r requirements.txt
venv\Scripts\python scripts\hash_password.py admin --output secrets\users.txt   # 输入密码
venv\Scripts\python web.py
# 访问 http://127.0.0.1:8001
```

外部客户端接入 `http://127.0.0.1:8001/openai/v1`，使用管理台生成的 `sk-...` API Key。

## 桌面版

```powershell
desktop\build.ps1        # 构建便携版（需要 Rust GNU 工具链 + 完整 mingw 工具集，见 desktop/README.md）
```

产物：`desktop\release\CodeBuddy2API\`（整个文件夹拷走即用）。运行数据位于 `%APPDATA%\CodeBuddy2API\`。

## 自定义上游

默认上游为中国站 `https://copilot.tencent.com`。可通过 `.env` 配置：

```dotenv
CODEBUDDY_API_ENDPOINT=https://your.endpoint.example
CODEBUDDY_ALLOWED_API_ENDPOINTS=https://your.endpoint.example
CODEBUDDY_MODELS=model-a,model-b
```

## 许可与来源

本项目基于 [IceeAn/codebuddy2api](https://github.com/IceeAn/codebuddy2api)（MIT）二次开发，完整保留了上游 Git 提交历史。历史中移除的 `.github/workflows` 等上游 CI 配置仍可从上游仓库获取。
