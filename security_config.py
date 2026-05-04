"""
安全配置模块
集中管理安全相关的设置和配置
"""

import os
import secrets
from datetime import timedelta

class SecurityConfig:
    """安全配置类"""
    
    # 会话安全配置
    SESSION_COOKIE_SECURE = False  # 仅通过HTTPS传输cookie (开发环境设为False)
    SESSION_COOKIE_HTTPONLY = True  # 防止JavaScript访问cookie
    SESSION_COOKIE_SAMESITE = 'Lax'  # 防止CSRF攻击
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=30)  # 会话超时时间
    
    # 密码安全配置
    PASSWORD_MIN_LENGTH = 8
    PASSWORD_REQUIRE_UPPERCASE = True
    PASSWORD_REQUIRE_LOWERCASE = True
    PASSWORD_REQUIRE_DIGITS = True
    PASSWORD_REQUIRE_SPECIAL = True
    
    # API安全配置
    API_RATE_LIMIT = {
        'default': '100 per minute',
        'login': '5 per minute',
        'ai_analysis': '10 per minute',
        'trading': '30 per minute'
    }
    
    # CORS配置
    CORS_ORIGINS = []  # 允许的跨域源
    
    # 加密配置
    ENCRYPTION_ALGORITHM = 'AES-256-GCM'
    KEY_DERIVATION_ITERATIONS = 100000
    
    # 输入验证配置
    MAX_INPUT_LENGTH = {
        'username': 50,
        'email': 100,
        'strategy_name': 100,
        'api_key': 200,
        'secret_key': 200,
        'passphrase': 200
    }
    
    # 文件上传安全配置
    ALLOWED_EXTENSIONS = {'csv', 'json', 'txt'}
    MAX_FILE_SIZE = 16 * 1024 * 1024  # 16MB
    
    # WAF配置 - 恶意请求特征库
    SUSPICIOUS_PATTERNS = [
        '${IFS}', ';wget', ';curl', '; wget', '; curl', '&&echo', '&& echo',
        '/bin/sh', '/bin/bash', 'cmd.exe',
        'union select', 'information_schema',
        'list_base_config.php', 'CVE-2024-7120'
    ]
    
    @classmethod
    def generate_secret_key(cls):
        """生成安全的密钥"""
        return secrets.token_urlsafe(32)
    
    @classmethod
    def validate_password_strength(cls, password):
        """验证密码强度"""
        if len(password) < cls.PASSWORD_MIN_LENGTH:
            return False, f"密码长度至少需要{cls.PASSWORD_MIN_LENGTH}个字符"
        
        if cls.PASSWORD_REQUIRE_UPPERCASE and not any(c.isupper() for c in password):
            return False, "密码必须包含大写字母"
        
        if cls.PASSWORD_REQUIRE_LOWERCASE and not any(c.islower() for c in password):
            return False, "密码必须包含小写字母"
        
        if cls.PASSWORD_REQUIRE_DIGITS and not any(c.isdigit() for c in password):
            return False, "密码必须包含数字"
        
        if cls.PASSWORD_REQUIRE_SPECIAL and not any(not c.isalnum() for c in password):
            return False, "密码必须包含特殊字符"
        
        return True, "密码强度符合要求"
    
    @classmethod
    def sanitize_input(cls, input_string, max_length=None):
        """清理用户输入"""
        if not input_string:
            return ""
        
        # 移除前后空白
        sanitized = input_string.strip()
        
        # 限制长度
        if max_length and len(sanitized) > max_length:
            sanitized = sanitized[:max_length]
        
        # 移除潜在的恶意字符
        sanitized = sanitized.replace('<', '<').replace('>', '>')
        sanitized = sanitized.replace('"', '"').replace("'", "'")
        
        return sanitized
    
    @classmethod
    def validate_email_format(cls, email):
        """验证邮箱格式"""
        import re
        pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
        return bool(re.match(pattern, email))
    
    @classmethod
    def get_rate_limit_config(cls, endpoint):
        """获取速率限制配置"""
        return cls.API_RATE_LIMIT.get(endpoint, cls.API_RATE_LIMIT['default'])


class InputValidator:
    """输入验证器"""
    
    @staticmethod
    def validate_strategy_parameters(parameters):
        """验证策略参数"""
        if not isinstance(parameters, dict):
            return False, "参数必须是字典格式"
        
        # 验证MA策略参数
        if 'short_period' in parameters:
            if not isinstance(parameters['short_period'], int) or parameters['short_period'] <= 0:
                return False, "短期周期必须是正整数"
        
        if 'long_period' in parameters:
            if not isinstance(parameters['long_period'], int) or parameters['long_period'] <= 0:
                return False, "长期周期必须是正整数"
        
        # 验证CCI策略参数
        if 'period' in parameters:
            if not isinstance(parameters['period'], int) or parameters['period'] <= 0:
                return False, "周期必须是正整数"
        
        if 'threshold' in parameters:
            if not isinstance(parameters['threshold'], (int, float)):
                return False, "阈值必须是数字"
        
        # 验证布林带策略参数
        if 'std_dev' in parameters:
            if not isinstance(parameters['std_dev'], (int, float)) or parameters['std_dev'] <= 0:
                return False, "标准差必须是正数"
        
        return True, "参数验证通过"
    
    @staticmethod
    def validate_trading_symbol(symbol):
        """验证交易对格式"""
        import re
        pattern = r'^[A-Z]{3,10}-[A-Z]{3,10}$'
        return bool(re.match(pattern, symbol))
    
    @staticmethod
    def validate_amount(amount):
        """验证交易金额"""
        try:
            amount_float = float(amount)
            if amount_float <= 0:
                return False, "交易金额必须大于0"
            return True, "金额验证通过"
        except (ValueError, TypeError):
            return False, "交易金额必须是有效数字"


class SecurityHeaders:
    """安全头配置"""
    
    @staticmethod
    def get_headers():
        """获取安全头配置"""
        return {
            'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'DENY',
            'X-XSS-Protection': '1; mode=block',
            'Strict-Transport-Security': 'max-age=31536000; includeSubDomains',
            'Content-Security-Policy': "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; style-src 'self' 'unsafe-inline' https://cdn.bootcdn.net; font-src 'self' https://cdn.bootcdn.net; img-src 'self' data: https:;"
        }


# 创建全局实例
security_config = SecurityConfig()
input_validator = InputValidator()
security_headers = SecurityHeaders()
