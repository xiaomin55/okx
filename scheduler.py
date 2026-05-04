from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.executors.pool import ThreadPoolExecutor as APThreadPoolExecutor
from concurrent.futures import ThreadPoolExecutor, as_completed
from app import app
from models import db, Strategy, Position, ApiKey, Trade, RiskManagement, AIAnalysisLog
from datetime import datetime, timedelta
import time
from trading import execute_strategy, sync_order_status, apply_position_risk_management, get_market_data, sync_user_trades, sync_user_positions
from exchange_manager import get_exchange_trader
from ai_analyzer import AIAnalyzer
from utils import check_subscription
from monitoring import ensure_services_running
import logging
import sys
import os
import signal
import fcntl

from data_manager import DataManager
import threading

# Watchdog Configuration
WATCHDOG_TIMEOUT = 600  # 10 minutes timeout (Increased for AI tasks)
last_heartbeat_time = time.time()

class SchedulerWatchdog(threading.Thread):
    """
    Scheduler Watchdog Thread
    Monitors the last heartbeat time. If it exceeds the timeout, it assumes
    the scheduler is stuck or congested and forces a restart.
    """
    def __init__(self):
        super().__init__(daemon=True)
        self.running = True

    def run(self):
        logger.info(f"调度器看门狗已启动。超时时间: {WATCHDOG_TIMEOUT}秒")
        while self.running:
            time.sleep(60) # Check every minute
            elapsed = time.time() - last_heartbeat_time
            if elapsed > WATCHDOG_TIMEOUT:
                logger.critical(f"看门狗触发: 调度器已卡死 {elapsed:.1f}秒 (阈值: {WATCHDOG_TIMEOUT}秒)。正在强制重启...")
                # Force exit to trigger systemd restart
                # os._exit ensures immediate termination without cleanup (which might be stuck)
                os._exit(1)

# Initialize Watchdog
scheduler_watchdog = SchedulerWatchdog()

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('logs/app.log', encoding='utf-8')
    ]
)
logger = logging.getLogger('scheduler')

# 创建调度器
executors = {
    'default': APThreadPoolExecutor(50),
}

job_defaults = {
    'coalesce': True,
    'max_instances': 20
}

scheduler = BackgroundScheduler(executors=executors, job_defaults=job_defaults)

def fetch_market_data_task(trader, exchange, instId, interval):
    """Worker function to fetch market data via DataManager"""
    try:
        with app.app_context():
            # 1. Sync data (Fetch from API and save to DB)
            # Using a slightly higher limit to ensure continuity
            success, count = DataManager.sync_data(trader, exchange, instId, interval, limit=300)

            # 2. Get data from DB
            df = DataManager.get_kline_df(exchange, instId, interval, limit=300, trader=trader, require_fresh=True)
            return df
    except Exception as e:
        logger.error(f"获取 {instId} 的市场数据失败: {e}")
        return None

def execute_single_strategy_task(strategy_id, instId, amount, exchange, trader, market_data, use_ai_analysis):
    """Worker function to execute a single strategy"""
    start_time = time.time()
    try:
        # Create a new app context for this thread to avoid "Outside application context" errors
        # if using models directly. However, we are passing data in, so we might only need it
        # if execute_strategy accesses DB. execute_strategy DOES access DB.
        with app.app_context():
            # Re-fetch strategy to ensure session attached if needed, or just pass ID
            # But execute_strategy takes ID.
            
            if use_ai_analysis:
                ai_analyzer = AIAnalyzer()
                result, message = ai_analyzer.analyze_market_and_trade(strategy_id)
                success = bool(result)
            else:
                success, message = execute_strategy(strategy_id, instId, amount, exchange, trader=trader, market_data=market_data)
                
            duration = time.time() - start_time
            return success, message, duration, strategy_id
    except Exception as e:
        duration = time.time() - start_time
        logger.error(f"策略执行异常 (ID: {strategy_id}): {e}")
        return False, str(e), duration, strategy_id

def run_strategy_job():
    """运行所有激活的策略 (并行优化版)"""
    job_start_time = time.time()
    logger.info("开始执行策略任务 (并行)")
    
    with app.app_context():
        # 获取所有激活的策略 (排除手动交易策略)
        active_strategies = Strategy.query.filter_by(is_active=True, is_deleted=False).filter(Strategy.strategy_type != 'Manual').filter(Strategy.strategy_type != 'manual').all()
        
        if not active_strategies:
            logger.info("当前没有激活的策略需要运行")
            return

        trader_cache = {} # Key: api_key_id or (user_id, exchange)
        
        # 1. Prepare Tasks
        # Collection of unique market data requirements: (exchange, symbol, interval) -> trader
        market_data_tasks = {} 
        # Collection of strategy execution params
        strategy_tasks = [] 
        
        for strategy in active_strategies:
            try:
                # 检查用户订阅状态
                if strategy.user and not check_subscription(strategy.user):
                    logger.warning(f"用户 {strategy.user.username} 订阅已过期，跳过策略 {strategy.name} 执行")
                    continue
                    
                parameters = strategy.get_parameters()
                instId = parameters.get('symbol', 'BTC-USDT')
                exchange = parameters.get('exchange', 'OKX')
                
                # Resolve Trader
                trader = None
                trader_key = None
                api_key_id = parameters.get('api_key_id')
                
                if api_key_id:
                    trader_key = f"id_{api_key_id}"
                    trader = trader_cache.get(trader_key)
                    if not trader:
                        api_key = ApiKey.query.filter_by(id=api_key_id, user_id=strategy.user_id).first()
                        if api_key:
                            trader = get_exchange_trader(api_key)
                            if trader:
                                trader_cache[trader_key] = trader
                                
                if not trader:
                    trader_key = f"u{strategy.user_id}_{exchange}"
                    trader = trader_cache.get(trader_key)
                    if not trader:
                        api_key = ApiKey.query.filter_by(user_id=strategy.user_id, exchange=exchange).first()
                        if not api_key:
                             api_keys = ApiKey.query.filter_by(user_id=strategy.user_id).all()
                             for k in api_keys:
                                 if k.exchange.upper() == exchange.upper():
                                     api_key = k
                                     break
                        if api_key:
                            trader = get_exchange_trader(api_key)
                            if trader:
                                trader_cache[trader_key] = trader

                # Trade Amount
                trade_amount = parameters.get('trade_amount')
                if trade_amount is None or trade_amount == '':
                    amount = 0.001
                else:
                    try:
                        amount = float(trade_amount)
                    except (TypeError, ValueError):
                        amount = 0.001
                
                use_ai_analysis = getattr(strategy, 'use_ai_analysis', False)
                interval = parameters.get('kline_interval', '15m')
                
                # Store Market Data Task (Only if we have a trader to fetch it)
                md_key = f"{exchange}_{instId}_{interval}"
                if trader and md_key not in market_data_tasks:
                    market_data_tasks[md_key] = (trader, exchange, instId, interval)
                
                # Special handling for HIGH_WIN_RATE strategy which needs D1 and H4 data
                if strategy.strategy_type == 'HIGH_WIN_RATE' and trader:
                    for htf in ['1d', '4h']:
                        htf_key = f"{exchange}_{instId}_{htf}"
                        if htf_key not in market_data_tasks:
                            market_data_tasks[htf_key] = (trader, exchange, instId, htf)
                
                # Store Strategy Task
                strategy_tasks.append({
                    'id': strategy.id,
                    'name': strategy.name,
                    'instId': instId,
                    'amount': amount,
                    'exchange': exchange,
                    'trader': trader,
                    'md_key': md_key,
                    'use_ai_analysis': use_ai_analysis
                })
                
            except Exception as e:
                logger.error(f"准备策略 {strategy.id} 时出错: {e}")

        # 2. Fetch Market Data in Parallel
        market_data_cache = {} # md_key -> df
        
        if market_data_tasks:
            logger.info(f"正在获取 {len(market_data_tasks)} 个交易对的市场数据...")
            # Increased max_workers to 20 to handle IO bound tasks faster
            with ThreadPoolExecutor(max_workers=20) as executor:
                future_to_md_key = {
                    executor.submit(fetch_market_data_task, t, exc, i, inv): k 
                    for k, (t, exc, i, inv) in market_data_tasks.items()
                }
                
                for future in as_completed(future_to_md_key):
                    key = future_to_md_key[future]
                    try:
                        # Reduced timeout to 15s
                        df = future.result(timeout=15)
                        if df is not None and len(df) >= 20:
                            market_data_cache[key] = df
                    except Exception as e:
                        logger.error(f"获取 {key} 的市场数据失败: {e}")

        # 3. Execute Strategies in Parallel
        logger.info(f"正在并行执行 {len(strategy_tasks)} 个策略...")
        
        with ThreadPoolExecutor(max_workers=10) as executor:
            future_to_strategy = {
                executor.submit(
                    execute_single_strategy_task, 
                    task['id'], 
                    task['instId'], 
                    task['amount'], 
                    task['exchange'], 
                    task['trader'], 
                    market_data_cache.get(task['md_key']), 
                    task['use_ai_analysis']
                ): task 
                for task in strategy_tasks
            }
            
            for future in as_completed(future_to_strategy):
                task = future_to_strategy[future]
                name = task['name']
                try:
                    # Reduced timeout to 30s to fail fast
                    # Increased to 320s to allow AI strategies (DeepSeek) to complete
                    success, message, duration, _ = future.result(timeout=320)
                    
                    # Log execution time per strategy
                    # Increase threshold to 3.0s as network calls (OKX API) can naturally take 1-2s
                    if duration > 3.0:
                         logger.warning(f"策略 {name} 执行耗时: {duration:.2f}s")
                    else:
                         logger.info(f"策略 {name} 执行耗时: {duration:.2f}s")

                    if success:
                        logger.info(f"策略 {name} 执行成功: {message}")
                    else:
                        if "无交易信号" in str(message) or "无明显信号" in str(message) or "hold" in str(message).lower() or "已有持仓" in str(message) or "已有未完成订单" in str(message):
                             logger.info(f"策略 {name} 运行中: {message}")
                        else:
                             logger.warning(f"策略 {name} 执行失败: {message}")
                except Exception as e:
                    logger.error(f"策略 {name} 执行超时或异常: {e}")

    total_duration = time.time() - job_start_time
    logger.info(f"所有策略执行完毕，总耗时: {total_duration:.2f}秒")
    
    # Update heartbeat on successful strategy execution cycle
    global last_heartbeat_time
    last_heartbeat_time = time.time()

def run_order_sync_job():
    """同步订单状态任务"""
    with app.app_context():
        try:
            # 1. 同步已知订单的状态
            sync_order_status()
        except Exception as e:
            logger.error(f"订单同步任务异常: {str(e)}")

def run_trade_history_sync_job():
    """同步所有用户的最新成交记录 (捕获手动交易等)"""
    with app.app_context():
        try:
            # 获取所有配置了API Key的用户
            users = db.session.query(ApiKey.user_id).distinct().all()
            for (uid,) in users:
                try:
                    api_keys = ApiKey.query.filter_by(user_id=uid).all()
                    for api_key in api_keys:
                        try:
                            sync_user_trades(uid, api_key)
                            sync_user_positions(uid, api_key)
                        except Exception as e:
                            logger.error(f"同步用户 {uid} 在 {api_key.exchange} 的交易失败: {e}")
                except Exception as e:
                    logger.error(f"同步用户 {uid} 的交易出错: {e}")
        except Exception as e:
            logger.error(f"成交记录同步任务异常: {str(e)}")

def run_ai_analysis_job():
    """运行AI市场分析任务"""
    with app.app_context():
        # 检查是否有启用了AI分析的激活策略
        active_ai_strategies = Strategy.query.filter_by(is_active=True, use_ai_analysis=True, is_deleted=False).all()
        if not active_ai_strategies:
            return

        ai_analyzer = AIAnalyzer()
        
        for strategy in active_ai_strategies:
            try:
                # 区分不同类型的AI任务
                # 对于 HIGH_WIN_RATE 策略，AI 仅作为信号确认（在 execute_strategy 中触发），不运行独立的周期性 AI 分析
                if strategy.strategy_type == 'HIGH_WIN_RATE':
                    continue

                # 这里主要运行实时的市场分析和交易决策
                result, message = ai_analyzer.analyze_market_and_trade(strategy.id)
                if result:
                    logger.info(f"策略 {strategy.name} AI分析完成: {result.get('action')}")
            except Exception as e:
                logger.error(f"策略 {strategy.name} AI分析任务异常: {str(e)}")

def run_daily_review_job():
    """运行每日复盘任务"""
    with app.app_context():
        # 针对 HIGH_WIN_RATE 策略或启用了 AI 分析的策略
        strategies = Strategy.query.filter_by(is_active=True, is_deleted=False).all()
        
        ai_analyzer = AIAnalyzer()
        
        for strategy in strategies:
            # Check if auto_optimize is enabled in parameters
            params = strategy.get_parameters()
            auto_optimize = params.get('auto_optimize', False)

            # 仅对 HIGH_WIN_RATE 或明确启用 AI 或开启自动优化的策略进行复盘
            if strategy.strategy_type in ['HIGH_WIN_RATE'] or strategy.use_ai_analysis or auto_optimize:
                try:
                    logger.info(f"开始每日复盘: {strategy.name}")
                    result, error = ai_analyzer.perform_daily_review(strategy.id, auto_apply=auto_optimize)
                    if error:
                        logger.error(f"策略 {strategy.name} 复盘失败: {error}")
                    else:
                        logger.info(f"策略 {strategy.name} 复盘完成。评分: {result.get('score')}")
                except Exception as e:
                    logger.error(f"策略 {strategy.name} 复盘异常: {str(e)}")

def run_strategy_recycle_cleanup():
    with app.app_context():
        cutoff = datetime.utcnow() - timedelta(days=30)
        expired = Strategy.query.filter_by(is_deleted=True).filter(
            Strategy.deleted_at.isnot(None),
            Strategy.deleted_at <= cutoff
        ).all()
        if not expired:
            return
        for strategy in expired:
            trades = Trade.query.filter_by(strategy_id=strategy.id).all()
            for trade in trades:
                trade.strategy_id = None
                trade.notes = (trade.notes or "") + f" [原策略: {strategy.name}]"
            RiskManagement.query.filter_by(strategy_id=strategy.id).delete()
            AIAnalysisLog.query.filter_by(strategy_id=strategy.id).delete()
            Position.query.filter_by(strategy_id=strategy.id).delete()
            db.session.delete(strategy)
        db.session.commit()

def run_service_monitor_job():
    """运行服务监控和自动修复任务"""
    global last_heartbeat_time
    with app.app_context():
        try:
            results = ensure_services_running()
            logger.info(f"服务监控检查结果: {results}")
            
            # Update heartbeat
            current_time = time.time()
            last_heartbeat_time = current_time
            with open("scheduler_heartbeat.txt", "w") as f:
                f.write(str(current_time))
                
        except Exception as e:
            logger.error(f"服务监控任务异常: {e}")

def run_risk_management_job():
    """运行风控检查任务 (止盈止损) - 优化版：并行获取价格"""
    with app.app_context():
        try:
            # 获取所有未平仓位 (仅获取激活且未删除策略的持仓)
            positions = Position.query.join(Strategy).filter(Position.status == 'open', Strategy.is_active == True, Strategy.is_deleted == False).all()
            if not positions:
                return

            # 1. 预处理：收集需要检查的策略和交易对
            trader_cache = {} # Key: trader_key
            price_cache = {} # Key: (exchange, symbol)
            
            # 待获取价格的列表
            symbols_to_fetch = set() # Set of (exchange, symbol, trader_key)
            
            # 临时存储 pos -> trader 映射，避免重复查找
            pos_trader_map = {} 

            for pos in positions:
                if not pos.strategy or not pos.strategy.is_active or getattr(pos.strategy, 'is_deleted', False):
                    continue
                
                # 获取 Trader
                trader = None
                trader_key = None
                
                # 尝试通过策略绑定的 API Key 获取
                if pos.strategy:
                    params = pos.strategy.get_parameters()
                    api_key_id = params.get('api_key_id')
                    if api_key_id:
                        trader_key = f"id_{api_key_id}"
                        trader = trader_cache.get(trader_key)
                        if not trader:
                            api_key = ApiKey.query.filter_by(id=api_key_id, user_id=pos.user_id).first()
                            if api_key:
                                trader = get_exchange_trader(api_key)
                                if trader:
                                    trader_cache[trader_key] = trader
                
                # 如果没有绑定或找不到，回退到按交易所查找
                if not trader:
                    trader_key = f"u{pos.user_id}_{pos.exchange}"
                    trader = trader_cache.get(trader_key)
                    if not trader:
                        api_key = ApiKey.query.filter_by(user_id=pos.user_id, exchange=pos.exchange).first()
                        if not api_key:
                             # Try fallback search
                             api_keys = ApiKey.query.filter_by(user_id=pos.user_id).all()
                             for k in api_keys:
                                 if k.exchange.upper() == pos.exchange.upper():
                                     api_key = k
                                     break
                        if api_key:
                            trader = get_exchange_trader(api_key)
                            if trader:
                                trader_cache[trader_key] = trader
                
                if trader:
                    pos_trader_map[pos.id] = trader
                    
                    price_key = f"{pos.exchange}_{pos.symbol}"
                    if price_key not in price_cache:
                        symbols_to_fetch.add((pos.exchange, pos.symbol, trader_key))
                        price_cache[price_key] = None # Placeholder

            # 2. 并行获取价格 (使用 ThreadPoolExecutor)
            def fetch_price(item):
                exc, sym, t_key = item
                t = trader_cache.get(t_key)
                if not t: return None
                try:
                    ticker = t.get_ticker(sym)
                    if ticker and ticker.get('code') == '0' and ticker.get('data'):
                         return float(ticker['data'][0].get('last', 0))
                except Exception as e:
                    logger.error(f"获取 {sym} 价格失败: {e}")
                return None

            if symbols_to_fetch:
                # 限制最大并发数为 10，避免过多连接
                with ThreadPoolExecutor(max_workers=10) as executor:
                    future_to_item = {executor.submit(fetch_price, item): item for item in symbols_to_fetch}
                    for future in future_to_item:
                        item = future_to_item[future]
                        exc, sym, _ = item
                        p_key = f"{exc}_{sym}"
                        try:
                            price = future.result()
                            if price:
                                price_cache[p_key] = price
                        except Exception as e:
                            logger.error(f"获取价格异常: {e}")

            # 3. 执行风控检查 (并行化)
            def execute_risk_check_task(strategy_id, symbol, current_price, trader):
                with app.app_context():
                    try:
                        strategy = Strategy.query.get(strategy_id)
                        if strategy:
                            apply_position_risk_management(strategy, symbol, current_price, trader)
                    except Exception as e:
                        logger.error(f"异步风控检查 {symbol} 失败: {e}")

            checked_keys = set()
            risk_futures = []
            
            with ThreadPoolExecutor(max_workers=10) as executor:
                for pos in positions:
                    if pos.id not in pos_trader_map:
                        continue
                    
                    # 检查是否已经检查过该策略下的该币种 (保持原有去重逻辑)
                    key = (pos.strategy_id, pos.symbol)
                    if key in checked_keys:
                        continue
                    checked_keys.add(key)
                    
                    trader = pos_trader_map[pos.id]
                    price_key = f"{pos.exchange}_{pos.symbol}"
                    current_price = price_cache.get(price_key)
                    
                    if not current_price or current_price <= 0:
                        continue
                    
                    # 提交任务
                    risk_futures.append(executor.submit(execute_risk_check_task, pos.strategy_id, pos.symbol, current_price, trader))
                
                # 等待所有任务完成
                for f in risk_futures:
                    try:
                        f.result()
                    except Exception as e:
                        logger.error(f"风控检查任务错误: {e}")

        except Exception as e:
            logger.error(f"风控管理任务失败: {e}")

def start_scheduler():
    """启动调度器"""
    # Pre-load data before starting jobs
    try:
        DataManager.preload_all_active_strategies()
    except Exception as e:
        logger.error(f"数据预加载失败: {e}")

    scheduler.add_job(run_strategy_job, 'interval', seconds=30, id='strategy_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_order_sync_job, 'interval', seconds=60, id='order_sync_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_trade_history_sync_job, 'interval', seconds=60, id='trade_history_sync_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_risk_management_job, 'interval', seconds=15, id='risk_management_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_ai_analysis_job, 'interval', minutes=30, id='ai_analysis_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_daily_review_job, 'cron', hour=0, minute=0, id='daily_review_job', max_instances=1, coalesce=True)

    scheduler.add_job(run_strategy_recycle_cleanup, 'cron', hour=1, minute=30, id='strategy_recycle_cleanup', max_instances=1, coalesce=True)

    scheduler.add_job(run_service_monitor_job, 'interval', minutes=1, id='service_monitor_job', max_instances=1, coalesce=True)

    scheduler.start()
    logger.info("交易策略调度器已启动")

    try:
        if not scheduler_watchdog.is_alive():
            scheduler_watchdog.start()
            logger.info("调度器看门狗启动成功")
    except RuntimeError:
        pass

    # Write initial heartbeat
    try:
        with open("scheduler_heartbeat.txt", "w") as f:
            f.write(str(time.time()))
    except Exception as e:
        logger.error(f"写入初始心跳失败: {e}")

def stop_scheduler():
    """停止调度器"""
    scheduler.shutdown()
    logger.info("交易策略调度器已停止")

if __name__ == '__main__':
    # File lock mechanism
    lock_file = 'scheduler.lock'
    fp = open(lock_file, 'w')
    try:
        fcntl.lockf(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except IOError:
        logger.info("调度器已在运行")
        sys.exit(1)

    def signal_handler(signum, frame):
        logger.info("收到停止调度器信号...")
        stop_scheduler()
        # Release lock
        try:
            os.remove(lock_file)
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    logger.info("正在启动调度器进程...")
    start_scheduler()
    
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        signal_handler(signal.SIGINT, None)
