"""
Redis缓存管理器
实现查询结果缓存、缓存策略和缓存监控功能
"""

import redis
import json
import time
import logging
import os
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Optional, Dict, List, Union

class RedisCacheManager:
    """Redis缓存管理器"""
    
    def __init__(self, host='localhost', port=6379, db=0, password=None, default_ttl=3600):
        """
        初始化Redis缓存管理器
        
        Args:
            host: Redis服务器地址
            port: Redis端口
            db: Redis数据库编号
            password: Redis密码
            default_ttl: 默认缓存过期时间（秒）
        """
        self.host = host
        self.port = port
        self.db = db
        self.password = password
        self.default_ttl = default_ttl
        self.logger = logging.getLogger(__name__)
        self.redis_client = None
        self.is_connected = False
        
        # 缓存统计
        self.stats = {
            'hits': 0,
            'misses': 0,
            'sets': 0,
            'deletes': 0,
            'errors': 0
        }
        
        self.connect()
    
    def connect(self) -> bool:
        """连接到Redis服务器"""
        try:
            self.redis_client = redis.Redis(
                host=self.host,
                port=self.port,
                db=self.db,
                password=self.password,
                decode_responses=True,
                socket_connect_timeout=5,
                socket_timeout=5,
                retry_on_timeout=True
            )
            
            # 测试连接
            self.redis_client.ping()
            self.is_connected = True
            self.logger.info(f"成功连接到Redis服务器 {self.host}:{self.port}")
            return True
            
        except Exception as e:
            self.is_connected = False
            self.logger.error(f"连接Redis服务器失败: {str(e)}")
            return False
    
    def is_available(self) -> bool:
        """检查Redis是否可用"""
        if not self.is_connected:
            return self.connect()
        
        try:
            self.redis_client.ping()
            return True
        except Exception:
            self.is_connected = False
            return False
    
    def get(self, key: str) -> Optional[Any]:
        """
        从缓存获取数据
        
        Args:
            key: 缓存键
            
        Returns:
            缓存数据，如果不存在或过期则返回None
        """
        if not self.is_available():
            self.stats['misses'] += 1
            return None
        
        try:
            value = self.redis_client.get(key)
            if value:
                self.stats['hits'] += 1
                return json.loads(value)
            else:
                self.stats['misses'] += 1
                return None
        except Exception as e:
            self.stats['errors'] += 1
            self.logger.error(f"获取缓存失败 key={key}: {str(e)}")
            return None
    
    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> bool:
        """
        设置缓存数据
        
        Args:
            key: 缓存键
            value: 缓存值
            ttl: 过期时间（秒），None表示使用默认值
            
        Returns:
            是否设置成功
        """
        if not self.is_available():
            return False
        
        try:
            if ttl is None:
                ttl = self.default_ttl
            
            serialized_value = json.dumps(value, ensure_ascii=False)
            result = self.redis_client.setex(key, ttl, serialized_value)
            
            if result:
                self.stats['sets'] += 1
                return True
            else:
                return False
                
        except Exception as e:
            self.stats['errors'] += 1
            self.logger.error(f"设置缓存失败 key={key}: {str(e)}")
            return False
    
    def delete(self, key: str) -> bool:
        """
        删除缓存数据
        
        Args:
            key: 缓存键
            
        Returns:
            是否删除成功
        """
        if not self.is_available():
            return False
        
        try:
            result = self.redis_client.delete(key)
            if result > 0:
                self.stats['deletes'] += 1
                return True
            return False
        except Exception as e:
            self.stats['errors'] += 1
            self.logger.error(f"删除缓存失败 key={key}: {str(e)}")
            return False
    
    def exists(self, key: str) -> bool:
        """检查缓存键是否存在"""
        if not self.is_available():
            return False
        
        try:
            return self.redis_client.exists(key) > 0
        except Exception:
            return False
    
    def get_ttl(self, key: str) -> Optional[int]:
        """获取缓存剩余生存时间"""
        if not self.is_available():
            return None
        
        try:
            ttl = self.redis_client.ttl(key)
            return ttl if ttl > 0 else None
        except Exception:
            return None
    
    def clear_pattern(self, pattern: str) -> int:
        """
        清除匹配模式的缓存键
        
        Args:
            pattern: 键模式（支持通配符）
            
        Returns:
            删除的键数量
        """
        if not self.is_available():
            return 0
        
        try:
            keys = self.redis_client.keys(pattern)
            if keys:
                deleted = self.redis_client.delete(*keys)
                self.stats['deletes'] += deleted
                return deleted
            return 0
        except Exception as e:
            self.logger.error(f"清除模式缓存失败 pattern={pattern}: {str(e)}")
            return 0
    
    def clear_all(self) -> bool:
        """清除所有缓存"""
        if not self.is_available():
            return False
        
        try:
            self.redis_client.flushdb()
            self.logger.info("所有缓存已清除")
            return True
        except Exception as e:
            self.logger.error(f"清除所有缓存失败: {str(e)}")
            return False
    
    def get_stats(self) -> Dict[str, Any]:
        """获取缓存统计信息"""
        hit_rate = 0
        total_operations = self.stats['hits'] + self.stats['misses']
        if total_operations > 0:
            hit_rate = self.stats['hits'] / total_operations * 100
        
        return {
            'hits': self.stats['hits'],
            'misses': self.stats['misses'],
            'sets': self.stats['sets'],
            'deletes': self.stats['deletes'],
            'errors': self.stats['errors'],
            'hit_rate': round(hit_rate, 2),
            'total_operations': total_operations,
            'is_connected': self.is_available(),
            'connection_info': {
                'host': self.host,
                'port': self.port,
                'db': self.db
            }
        }
    
    def reset_stats(self):
        """重置统计信息"""
        self.stats = {
            'hits': 0,
            'misses': 0,
            'sets': 0,
            'deletes': 0,
            'errors': 0
        }


class QueryResultCache:
    """查询结果缓存管理器"""
    
    def __init__(self, cache_manager: RedisCacheManager):
        self.cache_manager = cache_manager
        self.logger = logging.getLogger(__name__)
    
    def cache_query(self, ttl: int = 300):
        """
        查询结果缓存装饰器
        
        Args:
            ttl: 缓存过期时间（秒）
        """
        def decorator(func):
            @wraps(func)
            def wrapper(*args, **kwargs):
                # 生成缓存键
                cache_key = self._generate_cache_key(func.__name__, args, kwargs)
                
                # 尝试从缓存获取
                cached_result = self.cache_manager.get(cache_key)
                if cached_result is not None:
                    self.logger.debug(f"缓存命中: {cache_key}")
                    return cached_result
                
                # 执行查询并缓存结果
                self.logger.debug(f"缓存未命中: {cache_key}")
                result = func(*args, **kwargs)
                
                if result is not None:
                    self.cache_manager.set(cache_key, result, ttl)
                
                return result
            return wrapper
        return decorator
    
    def _generate_cache_key(self, func_name: str, args: tuple, kwargs: dict) -> str:
        """生成缓存键"""
        # 基于函数名、参数和关键字参数生成唯一键
        key_parts = [f"query:{func_name}"]
        
        # 添加位置参数
        for i, arg in enumerate(args):
            if isinstance(arg, (int, float, str, bool)):
                key_parts.append(f"arg{i}:{str(arg)}")
        
        # 添加关键字参数
        for key, value in sorted(kwargs.items()):
            if isinstance(value, (int, float, str, bool)):
                key_parts.append(f"{key}:{str(value)}")
        
        return ":".join(key_parts)
    
    def invalidate_query(self, pattern: str):
        """使匹配模式的查询缓存失效"""
        cache_pattern = f"query:{pattern}*"
        deleted_count = self.cache_manager.clear_pattern(cache_pattern)
        self.logger.info(f"使查询缓存失效 pattern={pattern}, 删除 {deleted_count} 个缓存项")
        return deleted_count


class CacheOptimizer:
    """缓存优化器"""
    
    def __init__(self, cache_manager: RedisCacheManager):
        self.cache_manager = cache_manager
        self.logger = logging.getLogger(__name__)
    
    def optimize_frequent_data(self, data_key: str, data_getter: callable, 
                             access_threshold: int = 10, ttl: int = 3600) -> Any:
        """
        优化频繁访问的数据
        
        Args:
            data_key: 数据键
            data_getter: 数据获取函数
            access_threshold: 访问阈值，超过此值则缓存
            ttl: 缓存过期时间
            
        Returns:
            数据
        """
        # 检查是否应该缓存
        access_count_key = f"access_count:{data_key}"
        
        if self.cache_manager.is_available():
            # 获取访问计数
            access_count = self.cache_manager.get(access_count_key) or 0
            
            # 如果访问频繁，尝试从缓存获取
            if access_count >= access_threshold:
                cached_data = self.cache_manager.get(data_key)
                if cached_data is not None:
                    return cached_data
            
            # 更新访问计数
            self.cache_manager.set(access_count_key, access_count + 1, ttl=86400)  # 24小时
        
        # 获取数据
        data = data_getter()
        
        # 如果访问频繁且数据有效，则缓存
        if (self.cache_manager.is_available() and 
            access_count >= access_threshold and 
            data is not None):
            self.cache_manager.set(data_key, data, ttl)
        
        return data
    
    def get_cache_analysis(self) -> Dict[str, Any]:
        """获取缓存分析报告"""
        if not self.cache_manager.is_available():
            return {'error': 'Redis不可用'}
        
        try:
            # 获取所有键
            keys = self.cache_manager.redis_client.keys('*')
            
            # 分析键模式
            key_patterns = {}
            for key in keys:
                prefix = key.split(':')[0] if ':' in key else key
                key_patterns[prefix] = key_patterns.get(prefix, 0) + 1
            
            # 获取内存使用情况
            memory_info = self.cache_manager.redis_client.info('memory')
            
            return {
                'total_keys': len(keys),
                'key_patterns': key_patterns,
                'memory_usage': memory_info.get('used_memory_human', 'N/A'),
                'memory_peak': memory_info.get('used_memory_peak_human', 'N/A'),
                'hit_rate': self.cache_manager.get_stats()['hit_rate'],
                'analysis_time': datetime.now().isoformat()
            }
        except Exception as e:
            self.logger.error(f"获取缓存分析失败: {str(e)}")
            return {'error': str(e)}


# 全局缓存管理器实例
def create_redis_manager():
    """创建Redis管理器实例，优先使用REDIS_URL环境变量，其次配置文件，最后默认值"""
    default_config = {
        'host': 'localhost',
        'port': 6379,
        'db': 0,
        'default_ttl': 1800
    }

    redis_url = os.environ.get('REDIS_URL', '')
    if redis_url:
        try:
            from urllib.parse import urlparse
            parsed = urlparse(redis_url)
            default_config['host'] = parsed.hostname or 'localhost'
            default_config['port'] = parsed.port or 6379
            if parsed.path and parsed.path != '/':
                path = parsed.path.lstrip('/')
                if path.isdigit():
                    default_config['db'] = int(path)
            if parsed.password:
                default_config['password'] = parsed.password
        except Exception as e:
            logging.getLogger(__name__).warning(f"解析REDIS_URL失败: {str(e)}")

    config_path = 'monitoring/redis_config.json'
    config = default_config.copy()

    if os.path.exists(config_path):
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                file_config = json.load(f)
                config.update(file_config)
        except Exception as e:
            logging.getLogger(__name__).error(f"加载Redis配置失败: {str(e)}")
            
    return RedisCacheManager(
        host=config.get('host', 'localhost'),
        port=config.get('port', 6379),
        db=config.get('db', 0),
        password=config.get('password'),
        default_ttl=config.get('default_ttl', 1800)
    )

cache_manager = create_redis_manager()

query_cache = QueryResultCache(cache_manager)
cache_optimizer = CacheOptimizer(cache_manager)


# 便捷函数
def get_cache_manager() -> RedisCacheManager:
    """获取缓存管理器实例"""
    return cache_manager

def get_query_cache() -> QueryResultCache:
    """获取查询缓存管理器实例"""
    return query_cache

def get_cache_optimizer() -> CacheOptimizer:
    """获取缓存优化器实例"""
    return cache_optimizer

def cache_query(ttl: int = 300):
    """便捷的查询缓存装饰器"""
    return query_cache.cache_query(ttl)

def invalidate_query_cache(pattern: str):
    """便捷的查询缓存失效函数"""
    return query_cache.invalidate_query(pattern)