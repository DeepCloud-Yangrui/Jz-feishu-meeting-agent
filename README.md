# 飞书AI会议助理：最小轮询代理

这个版本绕过当前租户暂不可见的 `vc.bot.meeting_activity_v1` 推送事件，使用 `lark-cli vc +meeting-events` 定时轮询会议活动。

## 前置条件

- Mac/Linux
- Python 3.9+
- 已配置并登录 `lark-cli`
- 机器人已加入正在进行的飞书会议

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

模型有三种触发方式：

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
