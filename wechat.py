"""
WeChat Bot
~~~~~~~~~~

一个基于 PC 微信 (wxauto) 和 Google Gemini (google-genai) 的自动回复机器人。
支持上下文理解（通过 Gemini 3.0 Pro）和 Google Search 联网搜索能力。

Author: [Your Name/Handle]
License: MIT
"""

import os
import sys
import time
import logging
import re
from collections import deque
from typing import Any, Optional, Tuple, Deque, Set

from dotenv import load_dotenv
from google import genai
from google.genai import types
from wxauto import WeChat

# 加载环境变量
load_dotenv()

# 配置日志输出
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)


class BotConfig:
    """机器人配置类，统一管理环境变量和常量"""
    
    # 微信监听设置
    TARGET_CHAT = os.getenv("WECHAT_TARGET") or "文件传输助手"
    POLL_INTERVAL = float(os.getenv("WECHAT_POLL_SEC", "2.0"))
    BOT_TRIGGER = os.getenv("BOT_TRIGGER", "@HunterBot")  # 触发词，为空则回复所有
    
    # Gemini 设置
    API_KEY = os.getenv("GEMINI_API_KEY", "")
    MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3-pro-preview")
    SYSTEM_PROMPT = os.getenv(
        "SYSTEM_PROMPT",
        "你是一个简洁、礼貌、中文优先的助手，回答控制在 120 字以内。"
    )
    
    # 调试模式
    DEBUG = os.getenv("WECHAT_DEBUG", "").lower() in ("1", "true", "yes")

    @classmethod
    def validate(cls):
        """检查必要配置"""
        if not cls.API_KEY:
            logger.error("缺少 GEMINI_API_KEY。请设置环境变量或在代码中填入。")
            sys.exit(1)


class WeChatBot:
    """微信机器人主类"""

    def __init__(self, config: BotConfig):
        self.config = config
        self.wx: Optional[WeChat] = None
        self.client: Optional[genai.Client] = None
        
        # 使用 deque 自动管理历史记录长度，替代手动 pop
        # last_seen_msgs: 记录最近处理过的消息内容，防止重复处理
        self.processed_msgs: Deque[str] = deque(maxlen=200)
        # bot_sent_msgs: 记录 Bot 自己发出的回复，防止 Bot 自问自答
        self.bot_sent_msgs: Deque[str] = deque(maxlen=200)
        
        # 上一次处理的原始消息文本，用于简单的去重
        self.last_text: Optional[str] = None

    def initialize(self):
        """初始化微信和 Gemini 客户端"""
        logger.info("正在初始化...")
        self.config.validate()

        # 1. 初始化 Gemini
        try:
            self.client = genai.Client(api_key=self.config.API_KEY)
            logger.info(f"Gemini 客户端已就绪 (Model: {self.config.MODEL_NAME})")
        except Exception as e:
            logger.error(f"Gemini 连接失败: {e}")
            sys.exit(1)

        # 2. 初始化微信
        try:
            self.wx = WeChat()
            # 兼容性处理：尝试调用 GetSession，新版可能不需要或已变更
            if hasattr(self.wx, "GetSession"):
                self.wx.GetSession()
            logger.info("已连接到微信客户端")
        except Exception as e:
            logger.error(f"微信连接失败，请确保微信已登录且在前台运行: {e}")
            sys.exit(1)

        # 3. 锁定目标聊天
        try:
            # 优先使用命令行参数作为目标
            target = sys.argv[1] if len(sys.argv) > 1 else self.config.TARGET_CHAT
            self.wx.ChatWith(target)
            logger.info(f"当前监听窗口: [{target}]")
            if self.config.BOT_TRIGGER:
                logger.info(f"触发关键词: [{self.config.BOT_TRIGGER}]")
            else:
                logger.warning("未设置触发词，将回复所有接收到的消息！")
        except Exception as e:
            logger.error(f"打开聊天窗口失败: {e}")
            sys.exit(1)

    def _extract_text(self, msg: Any) -> str:
        """
        从 wxauto 消息对象中提取纯文本。
        处理不同版本的 wxauto 返回格式差异 (str/dict/object)。
        """
        if msg is None:
            return ""
        if isinstance(msg, str):
            return msg.strip()
        if isinstance(msg, (list, tuple)):
            return " ".join(str(x).strip() for x in msg if x).strip()
        if isinstance(msg, dict):
            # 尝试常见的键名
            for key in ("msg", "message", "content", "text"):
                val = msg.get(key)
                if val:
                    return str(val).strip()
        # 对象属性检查
        if hasattr(msg, "content"):
            return str(msg.content).strip()
        
        return str(msg).strip()

    def _is_self_message(self, msg: Any, text: str) -> bool:
        """判断是否是自己发送的消息"""
        if msg is None: 
            return True
            
        # 1. 检查 type 属性
        if hasattr(msg, "type"):
            if str(msg.type).lower() in ("self", "sys", "system", "time"):
                return True
        
        # 2. 检查 sender 属性
        if hasattr(msg, "sender"):
            sender = str(msg.sender).lower()
            if sender in ("self", "我", ""):
                return True

        # 3. 检查是否在 Bot 已发送列表中 (兜底逻辑)
        if text in self.bot_sent_msgs:
            return True
            
        return False

    def _check_trigger(self, text: str) -> Tuple[bool, str]:
        """
        检查是否触发回复逻辑。
        返回: (是否触发, 清洗后的问题文本)
        """
        if not self.config.BOT_TRIGGER:
            return True, text

        trigger = self.config.BOT_TRIGGER.lower()
        if trigger in text.lower():
            # 使用正则移除触发词，保留剩余内容
            pattern = re.escape(self.config.BOT_TRIGGER)
            clean_text = re.sub(pattern, "", text, flags=re.IGNORECASE).strip()
            return True, clean_text
        
        return False, ""

    def _generate_ai_reply(self, question: str) -> str:
        """调用 Gemini API 生成回复"""
        try:
            contents = [
                types.Content(
                    role="user",
                    parts=[
                        types.Part.from_text(
                            text=f"{self.config.SYSTEM_PROMPT}\n\n用户：{question}\n助手："
                        ),
                    ],
                ),
            ]
            
            # 配置 Google Search 工具
            tools = [types.Tool(google_search=types.GoogleSearch())]
            config = types.GenerateContentConfig(tools=tools)

            full_response = ""
            #流式获取回复
            for chunk in self.client.models.generate_content_stream(
                model=self.config.MODEL_NAME,
                contents=contents,
                config=config,
            ):
                if chunk.text:
                    full_response += chunk.text
            
            return full_response.strip()

        except Exception as e:
            logger.error(f"Gemini API 调用出错: {e}")
            return "抱歉，我现在无法思考（API Error）。"

    def run(self):
        """启动主循环"""
        self.initialize()
        logger.info("Bot 已启动，开始轮询消息...")
        
        while True:
            try:
                # 获取当前窗口的所有消息
                msgs = self.wx.GetAllMessage()
                
                if not msgs:
                    time.sleep(self.config.POLL_INTERVAL)
                    continue

                latest_msg = msgs[-1]
                latest_text = self._extract_text(latest_msg)

                # --- 过滤逻辑开始 ---

                # 1. 基础去重：如果和上次看到的一样，跳过
                if not latest_text or latest_text == self.last_text:
                    time.sleep(self.config.POLL_INTERVAL)
                    continue
                
                # 更新 last_text
                self.last_text = latest_text

                # 2. 深度去重：检查是否在处理历史中
                if latest_text in self.processed_msgs:
                    time.sleep(self.config.POLL_INTERVAL)
                    continue

                # 3. 自我检测：是否是自己发的消息
                if self._is_self_message(latest_msg, latest_text):
                    # 即使是自己发的，也加入历史记录防止重复判断
                    self.processed_msgs.append(latest_text)
                    time.sleep(self.config.POLL_INTERVAL)
                    continue

                # --- 消息处理逻辑 ---

                # 标记为已处理
                self.processed_msgs.append(latest_text)
                
                if self.config.DEBUG:
                    logger.debug(f"收到新消息: {latest_text}")

                # 检查触发词
                should_reply, question = self._check_trigger(latest_text)
                
                if not should_reply:
                    continue
                
                if not question:
                    logger.info(f"收到触发词但内容为空: {latest_text}")
                    continue

                logger.info(f"收到提问: {question}")
                
                # 生成回复
                reply = self._generate_ai_reply(question)
                
                if reply:
                    # 发送回微信
                    self.wx.SendMsg(reply)
                    logger.info(f"已回复: {reply[:30]}...")
                    
                    # 记录自己发出的内容
                    self.bot_sent_msgs.append(reply)
                    # 同时也加入处理历史，双重保险
                    self.processed_msgs.append(reply) 

                time.sleep(self.config.POLL_INTERVAL)

            except KeyboardInterrupt:
                logger.info("用户停止运行。")
                break
            except Exception as e:
                logger.error(f"运行时错误: {e}", exc_info=True)
                time.sleep(self.config.POLL_INTERVAL)


if __name__ == "__main__":
    # 实例化配置和 Bot
    bot_config = BotConfig()
    
    # 如果代码中没有硬编码 key 且环境变量也没设，这里可以做最后一次检查
    # bot_config.API_KEY = "你的KEY" 
    
    bot = WeChatBot(bot_config)
    bot.run()
