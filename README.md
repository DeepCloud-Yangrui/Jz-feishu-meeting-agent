# 飞书AI会议助理：最小轮询代理

这个版本绕过当前租户暂不可见的 `vc.bot.meeting_activity_v1` 推送事件，使用 `lark-cli vc +meeting-events` 定时轮询会议活动。会议内容默认按阶段记录，助手回复由阶段控制操作触发。

## 离线试用

在项目目录运行以下命令。只需 Python 3.9+ 和 Mac 或 Linux。

```bash
python3 demo.py --port 8765
```

打开 [本机控制台](http://127.0.0.1:8765/)，确认页面显示“离线演示”。如果端口已占用，可以用 `--port 0` 启动并打开终端输出的地址。直接打开 `control.html` 无法连接状态接口。

1. 查看两条模拟转写，点击“结束本阶段”，等待新发言进入暂存区。
2. 点击“阶段复盘”，检查总结、问题和行动项。可分别重新生成总结和提问。
3. 点击“发送复盘到会议”查看简报，取消或确认模拟发送。模拟成功后同一条简报不能重复发送。
4. 进入下一阶段，检查暂存发言已转入、历史阶段只读。也可以关闭后选择“恢复本阶段”。

演示使用独立临时目录，不加载 `.env`，不连接飞书或模型。按 Control+C 停止并清理演示数据。

## 飞书运行条件

- Mac/Linux
- Python 3.9+
- 已配置并登录 `lark-cli`
- 使用 `poll` 时机器人需已在会中，使用 `start` 时由程序主动入会

## 一条命令入会并启动代理

调试阶段不需要先单独执行 `meeting-join`。输入 9 位会议号后，代理会自动入会并启动轮询。按 `Control+C` 停止时会自动离会。

```bash
python3 meeting_agent.py start \
  --meeting-number <9位会议号> \
  --interval 10 \
  --periodic-seconds 600 \
  --mode llm
```

如果需要手动离会：

```bash
python3 meeting_agent.py leave --meeting-id <长meeting_id>
```

## 观察模式

观察模式只读取和记录新事件，不会自动发言。

```bash
python3 meeting_agent.py poll \
  --meeting-id <长meeting_id> \
  --interval 10 \
  --mode observe
```

运行时会把去重后的事件保存到 `runtime/events.ndjson`，处理状态保存到 `runtime/state.json`。

## 手动发送一条会中消息

```bash
python3 meeting_agent.py send \
  --meeting-id <长meeting_id> \
  --text "这是本地代理发送的测试消息"
```

## 模型模式

复制 `.env.example` 为 `.env`，填写 `DEEPSEEK_API_KEY`，确认 `DEEPSEEK_CHAT_URL` 和 `DEEPSEEK_MODEL` 与模型服务配置一致，再运行：

```bash
python3 meeting_agent.py poll \
  --meeting-id <长meeting_id> \
  --interval 10 \
  --mode llm
```

模型模式会启用上下文压缩和阶段复盘。默认不会因为定时、@机器人或出现机器人名称而自动发言。

如果需要兼容旧版的自动回复行为，可以显式增加 `--automatic-replies`：

```bash
python3 meeting_agent.py poll \
  --meeting-id <长meeting_id> \
  --interval 10 \
  --mode llm \
  --automatic-replies
```

旧版自动回复有三种触发方式：

1. 默认每 600 秒定时触发一次，可用 `--periodic-seconds` 修改。
2. 会中聊天 @ 机器人时触发。
3. 会中聊天或转写文本中出现机器人名字时触发。名字可通过 `--bot-names` 指定，多个名字用逗号分隔。

## 上下文压缩

代理会保存当前会议的全部人工文本。每轮轮询加入新文本后，接近配置的模型上下文预算时会主动调用模型生成结构化摘要，保留已确认事实、数字修订、提案、风险、未解决问题、行动负责人和决策时间点，然后继续用摘要加压缩后的新增原文作为上下文。

单个事件中的多段字幕或聊天文本会全部加入会议上下文，原始事件始终保存在 `runtime/events.ndjson`。默认预算参数如下，也可以通过环境变量调整：

```env
MODEL_CONTEXT_TOKENS=32768
CONTEXT_TRIGGER_RATIO=0.75
CONTEXT_RESERVED_TOKENS=2048
CONTEXT_SAFETY_TOKENS=4096
```

代码不设置每场建议数量上限。`--cooldown N` 只用于设置两次成功发言之间的最小间隔，默认是 0 秒。

## 分阶段会议控制

当前项目没有单独的前端依赖，先提供本地控制页面和 CLI 控制命令。启动会议轮询后，在另一个终端运行：

```bash
python3 meeting_agent.py control \
  --meeting-id <长meeting_id> \
  --host 127.0.0.1 \
  --port 8765
```

然后打开 `http://127.0.0.1:8765/`。控制页面提供以下按钮：

- 结束本阶段
- 阶段复盘
- 进入下一阶段
- 恢复本阶段

阶段复盘会在本地展示总结、待确认问题、结论、未解决事项和任务安排。只有在控制台查看简报预览并点击“确认发送”后，程序才会把预览中的文本发到会议。预览最多 180 字。明确失败可重试，缺少可靠回执、超时或中途退出会标记为结果未知，请先核对会中记录。相同阶段内的相同简报在成功或结果未知后均禁止重发。

观察模式允许记录、关闭和恢复阶段。复盘需要以 `--mode llm` 轮询同一会议。控制台只监听 `127.0.0.1`。

也可以从命令行操作当前阶段。

```bash
python3 meeting_agent.py stage close --meeting-id <长meeting_id>
python3 meeting_agent.py stage review --meeting-id <长meeting_id>
python3 meeting_agent.py stage summary --meeting-id <长meeting_id>
python3 meeting_agent.py stage questions --meeting-id <长meeting_id>
python3 meeting_agent.py stage next --meeting-id <长meeting_id> --title "技术方案讨论"
python3 meeting_agent.py stage rename --meeting-id <长meeting_id> --title "交付方案"
python3 meeting_agent.py stage context --meeting-id <长meeting_id> --info "明确本次交付的时间和负责人"
python3 meeting_agent.py stage reopen --meeting-id <长meeting_id>
python3 meeting_agent.py stage status --meeting-id <长meeting_id>
```

页面和 CLI 共用同一套阶段操作。关闭立即冻结原文，后续内容暂存，进入下一阶段或恢复时归入对应阶段。带有明确时间且发生在冻结边界之前或当时的迟到字幕单独保存在 `late_segments` 中。复盘和发送由轮询进程的后台线程处理。升级后不会重放旧的 `commands.ndjson`。

同一运行目录只允许一个轮询实例。重启同一场会议时会恢复已有状态，未完成的复盘可手动重试。切换会议会把旧状态归档到 `runtime/history/`。如需隔离多个运行目录，可在启动前设置环境变量 `MEETING_RUNTIME_DIR`，控制台和轮询进程须使用相同目录。会议原文、状态和日志包含敏感信息，请勿上传。

新阶段默认只携带会议级信息和历史阶段的结构化摘要，不会把前一阶段的完整原文直接放入当前 LLM 上下文。每个阶段的完整转写仍保存在状态文件中。


## 离线回归

```bash
python3 -m unittest discover -s tests -v
```

页面交互测试使用 Node.js。未安装 Node.js 时该项会跳过，其他测试使用 Python 标准库。
