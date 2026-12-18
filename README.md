# WorkBuddy 模型管家

本机 WorkBuddy 自定义模型配置网页：填写大模型地址与 API Key、动态获取模型列表、选择模型、搜索模型、复制/粘贴模型配置、保存/删除/测试模型、设置默认模型，查看并删除 WorkBuddy 本地对话与项目（分组，删除前自动备份数据库），并可一键重启 `workbuddy.service` 让配置生效。

- 本机访问：<http://127.0.0.1:8787>
- 局域网访问：`http://<本机局域网 IP>:8787`（默认监听 `0.0.0.0:8787`，本机 IP 可用 `hostname -I` 查看）
- 直接读写 WorkBuddy 官方配置：`~/.workbuddy/models.json`（原子写入，自动备份为 `models.json.bak`，文件权限 600）
- 管理 WorkBuddy 本地数据库：`~/.workbuddy/workbuddy.db` 中的对话与项目（软删除，自动备份到 `~/.workbuddy/db-backups/`，文件权限 600）
- 重启通过用户级 systemd 执行：`systemctl --user restart workbuddy.service`，重启后自动校验 `~/.workbuddy/logs/main.log` 中的 `Loaded custom models config from user` 加载记录

## 模型列表搜索

- 模型列表上方的搜索框会按**模型名称、模型 ID、接口地址**实时过滤；可输入多个关键词（用空格分隔），需要同时匹配。
- 搜索时标题下方显示“找到 N / 总数 个模型”，点击输入框右侧的 `×` 或空结果中的“清空搜索”即可恢复完整列表。
- 过滤只影响页面展示，不会修改 `models.json`；默认模型、测试、复制、编辑、删除等操作在过滤结果中仍可正常使用。

## 从接口获取模型列表

- 在编辑面板填写接口地址与 API Key（或勾选“该接口无需 API Key”）后，点击“获取模型列表”，会请求 `{接口根地址}/models` 并把返回的模型填入下方下拉框；只有一个模型时会自动选中并填入模型 ID。在下拉框中选择模型后会自动填入模型 ID，显示名为空时同时填入模型 ID。
- 获取多个模型时，下拉框右侧会出现搜索框，可按**模型 ID** 实时过滤（多个关键词用空格分隔，需同时匹配）；搜索框下方显示“找到 N / 总数 个模型”，没有匹配时下拉框会禁用并提示，点击 `×` 清空搜索即可恢复完整列表。
- 搜索只影响下拉框中的候选项，不会修改已填入的模型 ID；已选中的模型被搜索条件暂时隐藏时，清空搜索后会自动恢复选中。

## 复制与粘贴自定义模型

- **复制模型**：每张模型卡片上的“复制”按钮会把该模型的完整配置以 JSON 写入剪贴板（包含 API Key；原模型是默认模型时 JSON 中会带 `isDefault: true`，但粘贴后不会自动设为默认）。在 HTTPS 或 `127.0.0.1` 下优先使用浏览器剪贴板 API；在局域网 HTTP 页面或不支持自动复制的浏览器中会依次回退到 `execCommand('copy')` 和“手动复制”弹窗（自动全选文本，可点击“全选并重试复制”或按 `Ctrl+C`）。
- **粘贴模型**：点击“粘贴模型”打开粘贴弹窗，支持粘贴以下任一格式：
  - 单个模型 JSON 对象（如页面“复制”得到的文本）
  - 只包含一个模型的数组 `[{...}]`
  - `{ "model": {...} }` 或 `{ "models": [{...}] }`（只允许一个模型）
- 解析成功后不会直接保存，而是把字段填入“添加自定义模型”表单，确认或修改后点击“保存模型”才会写入 `models.json`：
  - 自动识别 `reasoning`、能力开关、Token 上限等全部字段；不会自动勾选“设为默认模型”。
  - 若模型 ID 已存在，会自动改为 `<id>-copy`、`<id>-copy-2` 等新 ID，并给显示名追加“副本”，避免覆盖原模型。
  - 粘贴内容不合法时会在弹窗内提示具体原因；在文本框中按 `Ctrl+Enter` 可直接解析。
- 在 `127.0.0.1` / HTTPS 且已授权剪贴板读取时，打开“粘贴模型”弹窗会自动尝试读取剪贴板；局域网 HTTP 页面受浏览器安全限制无法自动读取，直接在文本框按 `Ctrl+V` 粘贴即可。
- **注意**：复制的 JSON 含完整 API Key，请仅粘贴到可信的 WorkBuddy 模型管家页面，不要发到公开渠道。

## WorkBuddy 对话与项目管理

页面中部的“WorkBuddy 对话与项目”面板直接读取 `~/.workbuddy/workbuddy.db`（SQLite），无需关闭 WorkBuddy 即可管理：

- **对话（最近任务）**：列出本地可见对话以及云端对话，支持按标题、ID、项目名或目录多关键词搜索。
  - 本地对话可点击“删除”，语义与 WorkBuddy 自带的“删除对话”一致：**软删除**（写入正的 `deleted_at`、`updated_at` 并把 `unread` 清零），对话从 WorkBuddy 列表中隐藏。
  - **云端对话**由云端保存，在本工具中仅只读展示（标记“云端只读”），不能通过本工具删除；正在运行中的本地对话同样显示“运行中只读”，需先在 WorkBuddy 中停止后再删除。
  - 不会删除 `~/.workbuddy/projects/` 下的聊天记录文件。
- **项目（分组 / 空间）**：列出本地活跃项目及其已绑定对话数量、对应磁盘目录，支持按名称、ID 或目录搜索。
  - 点击“删除”默认**只移除分组**（软删除 `spaces` 记录）：项目下的对话会保留并解除绑定（`space_id` 置空），仍可在“全部任务”中查看。
  - 确认弹窗中可勾选“同时删除该分组下的所有对话”（默认不勾选）：勾选后会对该分组下所有本地可见对话一并做软删除；若其中有对话正在运行，会提示先在 WorkBuddy 中停止。
  - **不会删除磁盘上的项目文件夹**（例如 `~/WorkBuddy/<项目名>`），也不会修改 `workspaces` 表。
- **自动备份**：每次删除前都会用 SQLite 在线备份 API 生成一份一致性快照，保存到 `~/.workbuddy/db-backups/workbuddy-db-<时间戳>.db`（目录权限 700、文件权限 600），自动保留最近 10 份；备份失败会取消本次删除。
- **界面刷新**：删除后本页面会立即刷新；WorkBuddy 客户端如果正在运行且界面没有同步变化，重启 WorkBuddy 或刷新其界面即可看到结果（本工具不会自动重启 WorkBuddy，以免打断正在运行的任务）。

### 从备份恢复数据库

自动备份文件是完整的 SQLite 数据库副本。如需恢复某一份备份：

```bash
# 1. 先停止 WorkBuddy 本体（会中断正在运行的对话）
systemctl --user stop workbuddy.service

# 2. 保留当前数据库现场，然后替换为选定备份
cp ~/.workbuddy/workbuddy.db ~/.workbuddy/workbuddy.db.before-restore
cp ~/.workbuddy/db-backups/workbuddy-db-YYYYMMDD-HHMMSS-mmm.db ~/.workbuddy/workbuddy.db
rm -f ~/.workbuddy/workbuddy.db-wal ~/.workbuddy/workbuddy.db-shm
chmod 600 ~/.workbuddy/workbuddy.db

# 3. 重新启动 WorkBuddy
systemctl --user start workbuddy.service
```

> 恢复会覆盖备份时间点之后的全部本地对话/项目变更，请确认选定的是正确的时间点；恢复期间不要在网页上执行删除操作，操作前建议再复制一份 `workbuddy.db` 留底。也可以直接用 `ls -lt ~/.workbuddy/db-backups/` 查看可用备份。

## 局域网访问

服务默认绑定 `0.0.0.0:8787`，同一局域网内的其他电脑可直接用浏览器打开 `http://<本机局域网IP>:8787`。

1. 查看本机局域网 IP：`hostname -I`（例如本机为 `192.168.31.86`，则访问 `http://192.168.31.86:8787`）。
2. 如果系统启用了防火墙，需要放行 TCP `8787` 端口，例如：
   - Ubuntu/Debian（ufw）：`sudo ufw allow 8787/tcp`
   - firewalld：`sudo firewall-cmd --permanent --add-port=8787/tcp && sudo firewall-cmd --reload`
3. 如果只需本机访问，把 `workbuddy-model-manager.service` 中的 `--host 0.0.0.0` 改为 `--host 127.0.0.1`，然后 `systemctl --user daemon-reload && systemctl --user restart workbuddy-model-manager.service`。

> **安全提示**：本服务没有登录鉴权，面向可信局域网提供便利管理。能访问该端口的设备都可以修改或删除模型配置、查看并删除 WorkBuddy 本地对话与项目（分组）、触发 WorkBuddy 重启，并且 `/api/state` 会返回 `models.json` 中保存的 API Key 原文（页面中脱敏显示，但接口响应包含原文）。请仅在可信局域网内使用，不要把 8787 端口映射到公网；在公共 Wi-Fi 下建议改回仅监听 `127.0.0.1` 或用防火墙限制来源 IP。服务端已对 `POST` 请求校验 `Content-Type: application/json` 与同源 `Origin`，用于降低跨站请求伪造风险，但这不是登录鉴权，不能替代网络隔离。

## 目录

```
wbuddy_change_models/
├── server.py                          # Python 标准库后端（无第三方依赖）
├── static/                            # 单页前端（index.html / styles.css / app.js / favicon.svg）
│   └── fonts/noto-sans-sc*            # 本地中文字体子集，完全离线可用
├── workbuddy-model-manager.service    # systemd 用户服务单元
├── LICENSE
└── README.md
```

## 安装

```bash
git clone https://github.com/JohnFKS/wbuddy_change_models.git ~/workspace/workbuddy-model-manager
cd ~/workspace/workbuddy-model-manager

mkdir -p ~/.config/systemd/user
cp workbuddy-model-manager.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now workbuddy-model-manager.service
```

> 单元文件默认假设项目位于 `~/workspace/workbuddy-model-manager`（`%h` 会展开为当前用户主目录）。如果克隆到了其他目录，请修改 `workbuddy-model-manager.service` 中的 `WorkingDirectory`、`ExecStart` 与 `Documentation` 路径后再复制。
>
> 如需在未登录图形会话时也保持用户服务运行，可执行 `sudo loginctl enable-linger "$USER"`。

## 服务管理

服务以用户级 systemd 单元 `workbuddy-model-manager.service` 常驻，与 `workbuddy.service` 相互独立，重启 WorkBuddy 不会影响本网页服务。

### 网页服务（workbuddy-model-manager.service）

```bash
# 启动
systemctl --user start workbuddy-model-manager.service

# 停止
systemctl --user stop workbuddy-model-manager.service

# 重启（修改代码、单元文件或配置后）
systemctl --user restart workbuddy-model-manager.service

# 查看运行状态
systemctl --user status workbuddy-model-manager.service --no-pager

# 查看最近日志
journalctl --user -u workbuddy-model-manager.service -n 50 --no-pager

# 设置开机自启
systemctl --user enable workbuddy-model-manager.service

# 取消开机自启
systemctl --user disable workbuddy-model-manager.service
```

修改单元文件后需要重新加载并重启：

```bash
cp workbuddy-model-manager.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user restart workbuddy-model-manager.service
```

### WorkBuddy 主服务（workbuddy.service）

网页上的“重启 WorkBuddy”按钮等价于 `systemctl --user restart workbuddy.service`。也可以手动执行：

```bash
# 启动 WorkBuddy
systemctl --user start workbuddy.service

# 停止 WorkBuddy（会关闭 WorkBuddy 本体，请先保存正在进行的任务）
systemctl --user stop workbuddy.service

# 重启 WorkBuddy 使模型配置生效
systemctl --user restart workbuddy.service

# 查看 WorkBuddy 服务状态
systemctl --user status workbuddy.service --no-pager
```

## API 一览

所有 `POST` 请求需携带 `Content-Type: application/json`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 模型列表、默认模型、服务状态、配置路径 |
| POST | `/api/models` | 新增/更新模型 `{model, previousId}` |
| POST | `/api/models/delete` | 删除模型 `{id}` |
| POST | `/api/models/default` | 设置默认模型 `{id}`（`id: null` 可清除） |
| POST | `/api/fetch-models` | 推导并请求 `{base}/models` 获取模型列表 `{url, apiKey}` |
| POST | `/api/test-model` | 发送一条极短对话请求测试连通性 `{model}` |
| GET | `/api/service/status` | 查询 `workbuddy.service` 状态 |
| POST | `/api/service/restart` | 重启 `workbuddy.service` 并等待、校验配置加载日志 |
| GET | `/api/logs?limit=40` | 最近与自定义模型加载相关的 `main.log` 日志 |
| GET | `/api/workbuddy` | WorkBuddy 本地对话、项目（分组）列表与备份信息（云端对话只读展示） |
| POST | `/api/workbuddy/conversations/delete` | 软删除本地对话 `{id}`，删除前自动备份数据库 |
| POST | `/api/workbuddy/spaces/delete` | 移除本地项目/分组 `{id, deleteConversations}`；`deleteConversations` 默认 `false`（仅解绑对话），为 `true` 时同时软删除该分组下本地对话 |

## models.json 字段

与 WorkBuddy 原生“自定义模型”面板保持一致：

- 基础：`id`（模型 ID，唯一键）、`name`（显示名）、`vendor`、`url`（完整 Chat Completions 地址）、`apiKey`（仅支持可见 ASCII 字符；无需鉴权时省略）
- 能力开关：`supportsToolCall`、`supportsImages`、`supportsReasoning`、`onlyReasoning`、`useCustomProtocol`
- 推理参数：`reasoning.defaultEffort`（`minimal` / `low` / `medium` / `high` / `xhigh` / `max`）、`reasoning.supportedEfforts`、`reasoning.canDisableThinking`
- Token 上限：`maxInputTokens`、`maxOutputTokens`
- 默认模型：`isDefault: true`（设置某个模型为默认时会清除其他模型的该字段）

## 生效说明

1. 保存模型后配置立即写入 `models.json`，WorkBuddy 运行时会监听文件变化，但界面中的模型列表/默认项以重启后最可靠。
2. 点击“重启 WorkBuddy”会确认后执行 `systemctl --user restart workbuddy.service`，并校验启动日志出现 `Loaded custom models config from user`。
3. 默认模型通过 `isDefault` 生效：重启后新建会话默认使用该模型。若曾在 WorkBuddy 模型下拉框中手动选择过模型，界面会记住该选择（`localStorage: cb-newtask:model`）并优先于默认模型。
4. 若重启后日志未确认加载，可展开页面底部“WorkBuddy 加载日志”或执行 `journalctl --user -u workbuddy.service -n 50 --no-pager` 排查。

## 环境变量（可选）

- `WORKBUDDY_CONFIG_DIR` / `CODEBUDDY_CONFIG_DIR`：覆盖 WorkBuddy 配置目录（默认 `~/.workbuddy`）
- `WORKBUDDY_MODELS_FILE`：直接指定 `models.json` 路径
- `WORKBUDDY_DB_FILE`：覆盖对话/项目数据库路径（默认 `~/.workbuddy/workbuddy.db`；可指向临时副本用于测试）
- `WORKBUDDY_DB_BACKUP_DIR`：覆盖删除前自动备份目录（默认 `~/.workbuddy/db-backups`）
- `WBMM_HOST` / `WBMM_PORT`：后端监听地址与端口（默认 `0.0.0.0:8787`；仅本机使用可设为 `WBMM_HOST=127.0.0.1`）
