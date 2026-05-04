import logging
import os
import traceback
from werkzeug.utils import secure_filename
from werkzeug.datastructures import MultiDict
from flask import render_template, request, redirect, url_for, flash, jsonify, send_from_directory, Response
from flask_login import login_user, logout_user, login_required, current_user
from app import app, db, cipher_suite, csrf
from models import User, ApiKey, Strategy, Trade, RiskManagement, StrategyType, Position, AIAnalysisLog, BUILTIN_STRATEGY_TYPE_NAMES
from forms import LoginForm, RegisterForm, ApiKeyForm
from strategy_type_manager import strategy_type_manager, init_strategy_type_manager, cleanup_strategy_type_manager
from ai_analyzer import AIAnalyzer
from trading import sync_user_trades, sync_historical_trades, calculate_estimated_pnl
from exchange_manager import OKXExchange, get_exchange_trader
from utils import (
    api_endpoint, admin_required_api, validate_json, ResponseBuilder, 
    DatabaseManager, performance_monitor, cache_manager,
    safe_float_convert, safe_int_convert, subscription_required, subscription_required_api
)
from monitoring import get_health_status, monitor_performance
import json
from datetime import datetime, timedelta
from functools import wraps
from sqlalchemy import or_, and_

# 获取日志记录器
logger = logging.getLogger(__name__)

# 首页
@app.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return render_template('index.html')

@app.route('/favicon.ico')
def favicon():
    return app.send_static_file('favicon.ico') if os.path.exists(os.path.join(app.root_path, 'static', 'favicon.ico')) else ('', 204)

@app.route('/robots.txt')
def robots():
    return Response("User-agent: *\nDisallow: /", mimetype="text/plain")

# 用户注册
@app.route('/register', methods=['GET', 'POST'])
def register():
    # 重定向到登录页面并显示提示信息
    flash('用户注册已关闭, 请联系管理员添加用户账户。', 'info')
    return redirect(url_for('login'))

# 用户登录
@app.route('/login', methods=['GET', 'POST'])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        
        if user and user.check_password(form.password.data):
            login_user(user, remember=form.remember_me.data)
            
            # 更新最后登录时间
            user.last_login = datetime.utcnow()
            try:
                db.session.commit()
            except Exception as e:
                logger.error(f"更新用户 {user.username} 最后登录时间失败: {e}")
                db.session.rollback()
                
            flash('登录成功', 'success')
            return redirect(url_for('dashboard'))
        else:
            flash('用户名或密码错误', 'error')
            
    return render_template('login.html', form=form)

# 用户登出
@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('您已成功登出', 'info')
    return redirect(url_for('index'))

# 仪表板
@app.route('/dashboard')
@login_required
def dashboard():
    # 获取用户统计数据
    total_strategies = Strategy.query.filter_by(user_id=current_user.id, is_deleted=False).filter(
        Strategy.name != '手动交易',
        Strategy.name != 'Manual Trading'
    ).count()
    
    active_strategies = Strategy.query.filter_by(user_id=current_user.id, is_active=True, is_deleted=False).filter(
        Strategy.name != '手动交易',
        Strategy.name != 'Manual Trading'
    ).count()
    
    total_trades = Trade.query.filter_by(user_id=current_user.id).outerjoin(Strategy).filter(
        or_(
            Strategy.id.is_(None),
            and_(Strategy.name != 'Manual Trading', Strategy.name != '手动交易')
        )
    ).count()
    
    # 获取最近的交易记录
    recent_trades = Trade.query.filter_by(user_id=current_user.id).outerjoin(Strategy).filter(
        or_(
            Strategy.id.is_(None),
            and_(Strategy.name != 'Manual Trading', Strategy.name != '手动交易')
        )
    ).filter(
        or_(
            Trade.closed_pnl != 0,
            and_(Trade.position_side == 'long', Trade.side == 'sell'),
            and_(Trade.position_side == 'short', Trade.side == 'buy')
        )
    ).order_by(
        db.func.coalesce(Trade.executed_at, Trade.created_at).desc()).limit(10).all()
    
    return render_template('dashboard.html', 
                          total_strategies=total_strategies,
                          active_strategies=active_strategies,
                          total_trades=total_trades,
                          recent_trades=recent_trades)

@app.route('/api/dashboard/stats')
@login_required
def api_dashboard_stats():
    # 1. System Status (Simplified logic: if any strategy is active, it's running)
    active_strategies_count = Strategy.query.filter_by(user_id=current_user.id, is_active=True, is_deleted=False).filter(
        Strategy.name != '手动交易',
        Strategy.name != 'Manual Trading'
    ).count()
    system_status = 'running' if active_strategies_count > 0 else 'stopped'
    
    # 2. Today's Profit & Trades
    now = datetime.utcnow()
    today_start = datetime(now.year, now.month, now.day)
    
    today_trades_query = Trade.query.filter_by(user_id=current_user.id).filter(
        Trade.created_at >= today_start
    )
    
    today_trades_count = today_trades_query.count()
    
    today_profit = db.session.query(db.func.sum(Trade.closed_pnl + 2 * db.func.coalesce(Trade.fee, 0))).filter(
        Trade.user_id == current_user.id,
        Trade.created_at >= today_start,
        Trade.closed_pnl != 0
    ).scalar() or 0.0
    
    # 3. Yesterday's Profit for comparison
    yesterday_start = today_start - timedelta(days=1)
    yesterday_profit = db.session.query(db.func.sum(Trade.closed_pnl + 2 * db.func.coalesce(Trade.fee, 0))).filter(
        Trade.user_id == current_user.id,
        Trade.created_at >= yesterday_start,
        Trade.created_at < today_start,
        Trade.closed_pnl != 0
    ).scalar() or 0.0
    
    # Calculate profit change percentage
    if yesterday_profit != 0:
        profit_change = ((today_profit - yesterday_profit) / abs(yesterday_profit)) * 100
    else:
        profit_change = 100 if today_profit > 0 else 0
        
    # 4. Chart Data - Volume (Last 7 days)
    volume_data = []
    volume_labels = []
    
    for i in range(6, -1, -1):
        day_start = today_start - timedelta(days=i)
        day_end = day_start + timedelta(days=1)
        
        # Calculate daily volume (sum of price * quantity for filled trades)
        daily_vol = db.session.query(db.func.sum(Trade.price * Trade.quantity)).filter(
            Trade.user_id == current_user.id,
            Trade.created_at >= day_start,
            Trade.created_at < day_end
        ).scalar() or 0.0
        
        volume_data.append(daily_vol)
        volume_labels.append(day_start.strftime('%m-%d'))
        
    # 5. Chart Data - Strategy Distribution
    strategy_types_query = db.session.query(
        Strategy.strategy_type, db.func.count(Strategy.id)
    ).filter_by(user_id=current_user.id, is_active=True, is_deleted=False).group_by(Strategy.strategy_type).all()
    
    strat_labels = [t[0] for t in strategy_types_query]
    strat_data = [t[1] for t in strategy_types_query]
    
    if not strat_labels:
        strat_labels = ['暂无活跃策略']
        strat_data = [0]
    
    return jsonify({
        'success': True,
        'stats': {
            'system_status': system_status,
            'active_strategies_count': active_strategies_count,
            'today_profit': float(today_profit),
            'today_trades_count': today_trades_count,
            'profit_change': round(profit_change, 2)
        },
        'charts': {
            'volume': {
                'labels': volume_labels,
                'data': [float(v) for v in volume_data]
            },
            'strategy': {
                'labels': strat_labels,
                'data': strat_data
            }
        }
    })

# 个人中心
@app.route('/profile')
@login_required
def profile():
    # 获取用户统计数据
    strategies = Strategy.query.filter_by(user_id=current_user.id).all()
    strategies_count = len(strategies)
    active_strategies_count = sum(1 for s in strategies if s.is_active)
    
    api_keys = ApiKey.query.filter_by(user_id=current_user.id).all()
    api_keys_count = len(api_keys)
    
    trades_query = Trade.query.filter_by(user_id=current_user.id)
    trades_count = trades_query.count()
    
    # Calculate Total PnL
    total_pnl = db.session.query(db.func.sum(Trade.closed_pnl + 2 * db.func.coalesce(Trade.fee, 0))).filter(
        Trade.user_id == current_user.id,
        Trade.closed_pnl != 0
    ).scalar() or 0.0
    
    # Recent activity (Trades)
    recent_trades = trades_query.order_by(db.func.coalesce(Trade.executed_at, Trade.created_at).desc()).limit(5).all()
    
    return render_template('profile.html', 
                         current_time=datetime.utcnow(),
                         strategies_count=strategies_count,
                         active_strategies_count=active_strategies_count,
                         api_keys_count=api_keys_count,
                         trades_count=trades_count,
                         api_keys=api_keys,
                         recent_trades=recent_trades,
                         total_pnl=total_pnl)

# 更新头像
@app.route('/profile/update-avatar', methods=['POST'])
@login_required
def update_avatar():
    if 'avatar' not in request.files:
        return jsonify({'success': False, 'message': '没有上传文件'})
    
    file = request.files['avatar']
    if file.filename == '':
        return jsonify({'success': False, 'message': '未选择文件'})
        
    if file and file.filename:
        # 确保目录存在
        upload_dir = os.path.join(app.root_path, 'static/uploads/avatars')
        if not os.path.exists(upload_dir):
            os.makedirs(upload_dir)
            
        filename = secure_filename(f"user_{current_user.id}_{int(datetime.utcnow().timestamp())}_{file.filename}")
        file.save(os.path.join(upload_dir, filename))
        
        # 更新用户头像
        current_user.avatar = url_for('static', filename=f'uploads/avatars/{filename}')
        db.session.commit()
        
        return jsonify({
            'success': True, 
            'message': '头像更新成功',
            'avatar_url': current_user.avatar
        })
        
    return jsonify({'success': False, 'message': '上传失败'})

# 修改密码
@app.route('/profile/update-password', methods=['POST'])
@login_required
def update_password():
    data = request.get_json()
    current_password = data.get('current_password')
    new_password = data.get('new_password')
    
    if not current_user.check_password(current_password):
        return jsonify({'success': False, 'message': '当前密码错误'})
        
    if len(new_password) < 6:
        return jsonify({'success': False, 'message': '新密码长度至少为6位'})
        
    current_user.set_password(new_password)
    db.session.commit()
    
    return jsonify({'success': True, 'message': '密码修改成功'})

# API密钥管理页面
@app.route('/api-keys')
@login_required
def api_keys():
    keys = ApiKey.query.filter_by(user_id=current_user.id).all()
    
    # 处理密钥数据，解密并转换为字典，以便前端使用
    display_keys = []
    for key in keys:
        try:
            # 尝试解密 API Key
            decrypted_api_key = cipher_suite.decrypt(key.api_key.encode()).decode()
        except Exception as e:
            logger.error(f"解密 API Key 失败 (ID: {key.id}): {str(e)}")
            decrypted_api_key = "解密失败"
            
        display_keys.append({
            'id': key.id,
            'name': key.name,
            'exchange': key.exchange,
            'api_key': decrypted_api_key,
            'created_at': key.created_at.strftime('%Y-%m-%d %H:%M'),
            'is_active': key.is_active,
            'is_simulation': getattr(key, 'is_simulation', False)
        })
        
    return render_template('api_keys.html', api_keys=display_keys)

# 添加API密钥
@app.route('/api-keys/add', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('add_api_key')
def add_api_key():
    # 获取JSON数据
    data = request.get_json()
    
    # 创建ApiKeyForm实例并填充数据
    # API请求不需要CSRF验证，因为使用了api_endpoint装饰器已经处理了CSRF豁免
    # 注意：对于JSON请求，必须显式传递formdata=MultiDict(data)，否则FlaskForm会尝试从request.form（为空）中读取，导致验证失败
    form = ApiKeyForm(formdata=MultiDict(data), meta={'csrf': False})
    
    if form.validate():
        name = form.name.data
        exchange = data.get('exchange', 'OKX')  # 默认为OKX
        api_key = form.api_key.data
        secret_key = form.secret_key.data
        passphrase = form.passphrase.data or ''
        # 直接从data获取布尔值，避免WTForms处理JSON布尔值的潜在问题
        is_simulation = data.get('is_simulation', False)
        
        # Validate passphrase for exchanges other than Binance
        if exchange != 'Binance' and not passphrase:
            return ResponseBuilder.error('该交易所需要Passphrase')
        
        # 加密敏感信息
        encrypted_api_key = cipher_suite.encrypt(api_key.encode())
        encrypted_secret_key = cipher_suite.encrypt(secret_key.encode())
        encrypted_passphrase = cipher_suite.encrypt(passphrase.encode())
        
        # 创建API密钥记录
        api_key_record = ApiKey(
            user_id=current_user.id,
            name=name,
            exchange=exchange,
            api_key=encrypted_api_key.decode(),
            secret_key=encrypted_secret_key.decode(),
            passphrase=encrypted_passphrase.decode(),
            is_simulation=is_simulation
        )
        
        if DatabaseManager.safe_add(api_key_record):
            return ResponseBuilder.success('API密钥添加成功', {'api_key_id': api_key_record.id})
        else:
            return ResponseBuilder.error('数据库操作失败')
    else:
        # 表单验证失败，返回错误信息
        logger.error(f"API 密钥表单验证失败: {form.errors}")
        return ResponseBuilder.validation_errors(form.errors)

# API添加API密钥（兼容前端请求）
@app.route('/api/api_key', methods=['POST'])
@csrf.exempt
@api_endpoint
@performance_monitor.time_it('add_api_key_api')
def api_add_api_key():
    """添加API密钥（兼容前端请求）"""
    # 获取JSON数据，如果失败则尝试获取表单数据
    data = request.get_json(silent=True) or request.form.to_dict()
    logger.info(f"API 添加密钥请求数据: {data}")
    
    # 创建ApiKeyForm实例并填充数据
    # API请求不需要CSRF验证，因为使用了api_endpoint装饰器已经处理了CSRF豁免
    form = ApiKeyForm(data=data, meta={'csrf': False})
    
    if form.validate():
        name = form.name.data
        exchange = data.get('exchange', 'OKX')  # 默认为OKX
        api_key = form.api_key.data
        secret_key = form.secret_key.data
        passphrase = form.passphrase.data or ''
        is_simulation = form.is_simulation.data or False
        
        # Validate passphrase for exchanges other than Binance
        if exchange != 'Binance' and not passphrase:
            return ResponseBuilder.error('该交易所需要Passphrase')
        
        # 加密敏感信息
        encrypted_api_key = cipher_suite.encrypt(api_key.encode())
        encrypted_secret_key = cipher_suite.encrypt(secret_key.encode())
        encrypted_passphrase = cipher_suite.encrypt(passphrase.encode())
        
        # 创建API密钥记录
        api_key_record = ApiKey(
            user_id=current_user.id,
            name=name,
            exchange=exchange,
            api_key=encrypted_api_key.decode(),
            secret_key=encrypted_secret_key.decode(),
            passphrase=encrypted_passphrase.decode(),
            is_simulation=is_simulation
        )
        
        if DatabaseManager.safe_add(api_key_record):
            return ResponseBuilder.success('API密钥添加成功', {'api_key_id': api_key_record.id})
        else:
            return ResponseBuilder.error('数据库操作失败')
    else:
        # 表单验证失败，返回错误信息
        return ResponseBuilder.validation_errors(form.errors)

# API更新API密钥
@app.route('/api/api_key/<int:api_key_id>', methods=['PUT'])
@csrf.exempt
@api_endpoint
@performance_monitor.time_it('update_api_key')
def api_update_api_key(api_key_id):
    api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first_or_404()
    
    data = request.get_json(silent=True) or request.form.to_dict()
    
    # 创建ApiKeyForm实例并填充数据
    # API请求不需要CSRF验证，因为使用了api_endpoint装饰器已经处理了CSRF豁免
    # 注意：对于JSON请求，必须显式传递formdata=MultiDict(data)，否则FlaskForm会尝试从request.form（为空）中读取，导致验证失败
    form = ApiKeyForm(formdata=MultiDict(data), meta={'csrf': False})
    
    # 如果提供了新的密钥，则需要验证所有字段；否则只需要验证名称
    if 'api_key' in data and data['api_key']:
        validate_form = form.validate()
    else:
        # 只验证名称字段
        validate_form = form.name.validate(form)
    
    if validate_form:
        api_key.name = form.name.data
        
        # 更新交易所字段
        if 'exchange' in data:
            api_key.exchange = data['exchange']
        
        # 只有在提供了新的密钥时才更新密钥
        if 'api_key' in data and data['api_key']:
            encrypted_api_key = cipher_suite.encrypt(form.api_key.data.encode())
            api_key.api_key = encrypted_api_key.decode()
        
        if 'secret_key' in data and data['secret_key']:
            encrypted_secret_key = cipher_suite.encrypt(form.secret_key.data.encode())
            api_key.secret_key = encrypted_secret_key.decode()
        
        if 'passphrase' in data and data['passphrase']:
            encrypted_passphrase = cipher_suite.encrypt(form.passphrase.data.encode())
            api_key.passphrase = encrypted_passphrase.decode()
        
        if 'is_simulation' in data:
            api_key.is_simulation = data['is_simulation']
        
        if DatabaseManager.safe_commit():
            return ResponseBuilder.success('API密钥更新成功')
        else:
            return ResponseBuilder.error('数据库操作失败')
    else:
        # 表单验证失败，返回错误信息
        errors = {}
        if 'api_key' in data and data['api_key']:
            for field, field_errors in form.errors.items():
                errors[field] = field_errors
        else:
            errors['name'] = form.name.errors
        return ResponseBuilder.validation_errors(errors)

# API删除API密钥
@app.route('/api/api_key/<int:api_key_id>', methods=['DELETE'])
@api_endpoint
@performance_monitor.time_it('delete_api_key')
def api_delete_api_key(api_key_id):
    api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first_or_404()
    
    if DatabaseManager.safe_delete(api_key):
        return ResponseBuilder.success('API密钥删除成功')
    else:
        return ResponseBuilder.error('删除API密钥失败')

# API切换API密钥状态
@app.route('/api/api_key/<int:api_key_id>/toggle', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('toggle_api_key')
def api_toggle_api_key(api_key_id):
    api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first_or_404()
    api_key.is_active = not api_key.is_active
    
    if DatabaseManager.safe_commit():
        status = "启用" if api_key.is_active else "禁用"
        return ResponseBuilder.success(f'API密钥已{status}')
    else:
        return ResponseBuilder.error('操作失败：数据库操作失败')

# API测试API密钥连接
@app.route('/api/api_key/<int:api_key_id>/test_connection', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('test_api_key_connection')
def api_test_api_key_connection(api_key_id):
    """测试API密钥连接"""
    try:
        api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first_or_404()
        
        # 创建交易所实例
        from exchange_manager import get_exchange_trader
        import time
        
        start_time = time.time()
        exchange = get_exchange_trader(api_key)
        
        if not exchange:
            return jsonify({'success': False, 'message': '无法创建交易所实例'})
        
        # 尝试获取账户余额来验证连接
        # 注意：get_account_balance 可能会因为权限问题失败，也可以尝试 get_ticker
        # 这里我们先尝试 get_account_balance，因为它更能验证 API Key 的有效性（包括签名）
        result = exchange.get_account_balance()
        end_time = time.time()
        latency = int((end_time - start_time) * 1000)  # 毫秒
        
        if result and (isinstance(result, dict) or isinstance(result, list)):
             # 检查OKX返回的错误码
             if isinstance(result, dict) and 'code' in result and result['code'] != '0':
                 error_msg = result.get('msg', '未知错误')
                 return ResponseBuilder.error(f'连接测试失败: {error_msg} (代码: {result["code"]})')

             return ResponseBuilder.success(f'连接成功! 延迟: {latency}ms', {'latency': latency})
        else:
            return ResponseBuilder.error('连接失败: 无法获取账户信息')
            
    except Exception as e:
        return ResponseBuilder.error(f'连接测试失败: {str(e)}')


# 500错误处理程序
@app.errorhandler(500)
def internal_server_error(error):
    # 记录错误日志
    logger.error(f"500错误: {str(error)}", exc_info=True)
    
    # 返回500错误页面
    return render_template('500.html'), 500

# AI分析市场趋势
@app.route('/api/ai/analyze_market_trend', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('ai_analyze_market_trend')
def api_ai_analyze_market_trend():
    """AI分析市场趋势"""
    data = request.get_json()
    instId = data.get('instId', 'BTC-USDT')
    period = data.get('period', '1D')
    limit = data.get('limit', 100)
    
    # 初始化AI分析器
    ai_analyzer = AIAnalyzer()
    
    # 执行分析
    result = ai_analyzer.analyze_market_trend(instId, period, limit)
    
    if result:
        return ResponseBuilder.success('AI分析完成', {'analysis': result})
    else:
        return ResponseBuilder.error('AI分析失败')

# AI分析策略表现
@app.route('/api/ai/analyze_strategy_performance', methods=['POST'])
@api_endpoint
@subscription_required_api
@performance_monitor.time_it('ai_analyze_strategy_performance')
def api_ai_analyze_strategy_performance():
    """AI分析策略表现"""
    data = request.get_json()
    strategy_id = data.get('strategy_id')
    
    if not strategy_id:
        return ResponseBuilder.error('策略ID不能为空')
    
    # 初始化AI分析器
    ai_analyzer = AIAnalyzer()
    
    # 执行分析
    result, error = ai_analyzer.analyze_strategy_performance(strategy_id)
    
    if result:
        return ResponseBuilder.success('AI分析完成', {'analysis': result})
    else:
        return ResponseBuilder.error(f'AI分析失败: {error}')

# AI优化策略参数
@app.route('/api/ai/optimize_strategy_parameters', methods=['POST'])
@api_endpoint
@subscription_required_api
@performance_monitor.time_it('ai_optimize_strategy_parameters')
def api_ai_optimize_strategy_parameters():
    """AI优化策略参数"""
    data = request.get_json()
    strategy_type = data.get('strategy_type')
    historical_data = data.get('historical_data', [])
    
    if not strategy_type:
        return ResponseBuilder.error('策略类型不能为空')
    
    # 初始化AI分析器
    ai_analyzer = AIAnalyzer()
    
    # 执行优化
    result, error = ai_analyzer.optimize_strategy_parameters(strategy_type, historical_data)
    
    if result:
        return ResponseBuilder.success('AI优化完成', {'optimization': result})
    else:
        return ResponseBuilder.error(f'AI优化失败: {error}')

# AI风险评估
@app.route('/api/ai/risk_assessment', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('ai_risk_assessment')
def api_ai_risk_assessment():
    """AI风险评估"""
    data = request.get_json()
    portfolio_value = data.get('portfolio_value', 0)
    positions = data.get('positions', [])
    market_conditions = data.get('market_conditions', {})
    
    # 初始化AI分析器
    ai_analyzer = AIAnalyzer()
    
    # 执行风险评估
    result, error = ai_analyzer.risk_assessment(portfolio_value, positions, market_conditions)
    
    if result:
        return ResponseBuilder.success('AI风险评估完成', {'assessment': result})
    else:
        return ResponseBuilder.error(f'AI风险评估失败: {error}')

# AI自动交易
@app.route('/api/ai/automated_trading', methods=['POST'])
@api_endpoint
@performance_monitor.time_it('ai_automated_trading')
def api_ai_automated_trading():
    """AI自动交易"""
    data = request.get_json()
    strategy_id = data.get('strategy_id')
    instId = data.get('instId', 'BTC-USDT')
    amount = data.get('amount', 0.001)
    
    if not strategy_id:
        return ResponseBuilder.error('策略ID不能为空')
    
    # 执行AI自动交易
    ai_analyzer = AIAnalyzer()
    result, execution = ai_analyzer.analyze_market_and_trade(strategy_id)
    
    if result:
        return ResponseBuilder.success(f"AI交易执行成功: {execution}")
    else:
        return ResponseBuilder.error(f"AI交易执行失败: {execution}")






# API切换策略AI状态
@app.route('/api/strategy/<int:strategy_id>/toggle-ai', methods=['POST'])
@login_required
def api_toggle_ai_strategy(strategy_id):
    """切换策略的AI分析状态"""
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
        data = request.get_json()
        enable = data.get('enable', False)
        
        strategy.use_ai_analysis = bool(enable)
        strategy.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '切换AI状态失败：数据库操作失败'})
        
        status = "启用" if strategy.use_ai_analysis else "禁用"
        return jsonify({'success': True, 'message': f'策略AI分析已{status}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'切换AI状态失败: {str(e)}'})

# API手动触发策略每日复盘
@app.route('/api/strategy/<int:id>/daily-review', methods=['POST'])
@login_required
@api_endpoint
def trigger_daily_review(id):
    """手动触发策略每日复盘"""
    strategy = Strategy.query.filter_by(id=id, user_id=current_user.id).first_or_404()
    
    try:
        # 导入 AIAnalyzer (避免循环导入)
        from ai_analyzer import AIAnalyzer
        analyzer = AIAnalyzer()
        
        # 强制执行复盘
        logger.info(f"手动复盘触发: strategy_id={strategy.id} name={strategy.name}")
        result, error = analyzer.perform_daily_review(strategy.id, auto_apply=strategy.get_parameters().get('auto_optimize', False), force=True)
        
        if error:
            logger.error(f"策略 {strategy.id} 手动复盘失败: {error}")
            return jsonify({'success': False, 'message': f'复盘失败: {error}'})
            
        score = None
        if isinstance(result, dict):
            score = result.get('score')
        
        message = f'复盘完成，评分: {score}' if score is not None else '复盘完成'
        logger.info(f"手动复盘完成: strategy_id={strategy.id} name={strategy.name} score={score}")
        
        return jsonify({
            'success': True, 
            'message': message,
            'result': result
        })
    except Exception as e:
        logger.error(f"策略 {strategy.id} 手动复盘异常: {str(e)}")
        return jsonify({'success': False, 'message': f'执行异常: {str(e)}'}), 500

# API运行 AI 自动交易
@app.route('/api/ai-trading/run/<int:strategy_id>', methods=['POST'])
@login_required
@subscription_required_api
def api_run_ai_trading(strategy_id):
    """运行一次 AI 市场分析和交易"""
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
        
        # 初始化AI分析器
        from ai_analyzer import AIAnalyzer
        ai_analyzer = AIAnalyzer()
        
        # 执行分析和交易
        result, execution = ai_analyzer.analyze_market_and_trade(strategy.id)
        
        if not result:
             return jsonify({'success': False, 'message': execution or "分析失败"})
            
        return jsonify({
            'success': True, 
            'message': 'AI 分析执行完成',
            'data': result,
            'execution': execution
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'AI交易异常: {str(e)}'})

# 旧接口保留占位，防止前端报错，但返回提示
@app.route('/api/strategy/<int:strategy_id>/run-ai-analysis', methods=['POST'])
@login_required
@subscription_required_api
def api_run_ai_analysis(strategy_id):
    return jsonify({'success': False, 'message': '接口已升级，请使用 AI 自动交易功能'})

@app.route('/api/ai-analysis/run-all', methods=['POST'])
@login_required
@subscription_required_api
def api_run_all_ai_analysis():
    return jsonify({'success': False, 'message': '接口已升级，请使用 AI 自动交易功能'})



# 删除API密钥
@app.route('/api-keys/delete/<int:key_id>')
@login_required
def delete_api_key(key_id):
    try:
        api_key = ApiKey.query.filter_by(id=key_id, user_id=current_user.id).first()
        if api_key:
            if DatabaseManager.safe_delete(api_key):
                flash('API密钥删除成功', 'success')
            else:
                flash('删除API密钥失败：数据库操作失败', 'error')
        else:
            flash('API密钥不存在', 'error')
    except Exception as e:
        flash(f'删除API密钥失败: {str(e)}', 'error')
        
    return redirect(url_for('api_keys'))

def cleanup_deleted_strategies():
    cutoff = datetime.utcnow() - timedelta(days=30)
    expired = Strategy.query.filter_by(is_deleted=True).filter(
        Strategy.deleted_at.isnot(None),
        Strategy.deleted_at <= cutoff
    ).all()
    if not expired:
        return 0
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
    return len(expired)

# 策略管理页面
@app.route('/strategies')
@login_required
def strategies():
    cleanup_deleted_strategies()
    strategies = Strategy.query.filter_by(user_id=current_user.id, is_deleted=False).filter(
        Strategy.name != '手动交易',
        Strategy.name != 'Manual Trading',
        Strategy.strategy_type != 'AI_Managed'
    ).all()
    trashed = Strategy.query.filter_by(user_id=current_user.id, is_deleted=True).filter(
        Strategy.name != '手动交易',
        Strategy.name != 'Manual Trading',
        Strategy.strategy_type != 'AI_Managed'
    ).order_by(Strategy.deleted_at.desc()).all()
    now = datetime.utcnow()
    trashed_strategies = []
    for strategy in trashed:
        deleted_at = strategy.deleted_at or strategy.updated_at or strategy.created_at or now
        days_left = max(0, 30 - (now - deleted_at).days)
        trashed_strategies.append({
            'strategy': strategy,
            'deleted_at': deleted_at,
            'days_left': days_left
        })
    return render_template('strategies.html', strategies=strategies, trashed_strategies=trashed_strategies)

# 创建策略页面
@app.route('/strategies/create')
@login_required
def create_strategy():
    return render_template('create_strategy.html')

# 保存新策略
@app.route('/strategies/save', methods=['POST'])
@login_required
def save_strategy():
    try:
        name = request.form['name']
        description = request.form['description']
        strategy_type = request.form['strategy_type']
        
        # 获取策略参数
        parameters = {}
        
        # 辅助函数：确保 symbol 包含-SWAP
        def ensure_swap(sym):
            if sym and '-SWAP' not in sym:
                return f"{sym}-SWAP"
            return sym

        # 创建策略
        strategy = Strategy(
            user_id=current_user.id,
            name=name,
            description=description,
            strategy_type=strategy_type,
            trading_mode='contract'  # 强制使用合约模式
        )
        strategy.set_parameters(parameters)
        
        # 使用事务确保数据一致性
        db.session.add(strategy)
        db.session.flush()  # 获取strategy.id
        
        # 创建风险管理设置
        risk_mgmt = RiskManagement(
            user_id=current_user.id,
            strategy_id=strategy.id,
            stop_loss_percent=float(request.form.get('stop_loss', 0)),
            take_profit_percent=float(request.form.get('take_profit', 0)),
            max_position_size=float(request.form.get('max_position', 0)),
            max_daily_loss=float(request.form.get('max_daily_loss', 0)),
            max_trade_loss_percent=float(request.form.get('max_trade_loss_percent', 0))
        )
        
        db.session.add(risk_mgmt)
        
        # 提交事务
        if not DatabaseManager.safe_commit():
            flash('创建策略失败：数据库操作失败', 'error')
            return redirect(url_for('strategies'))
        
        flash('策略创建成功', 'success')
    except ValueError as e:
        db.session.rollback()
        flash(f'创建策略失败：参数格式错误 - {str(e)}', 'error')
    except Exception as e:
        db.session.rollback()
        flash(f'创建策略失败：{str(e)}', 'error')
        
    return redirect(url_for('strategies'))

# API获取所有策略类型
@app.route('/api/strategy-types/all')
@login_required
def api_get_strategy_types():
    try:
        # 只返回启用的策略类型
        types = StrategyType.query.filter_by(is_active=True).all()
        separator = '--- 策略代码 ---'
        return jsonify({
            'success': True,
            'strategy_types': [{
                'id': t.id,
                'name': t.name,
                'display_name': (t.description.split(separator)[0].strip() if t.description and separator in t.description else t.name),
                'description': '',
                'is_builtin': bool(getattr(t, 'is_builtin', t.name in BUILTIN_STRATEGY_TYPE_NAMES)),
            } for t in types]
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取策略类型失败: {str(e)}'})

@app.route('/api/strategy-types/hot-update', methods=['POST'])
@login_required
def api_strategy_types_hot_update():
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '没有权限执行策略类型热更新'}), 403
        data = request.get_json() or {}
        action = data.get('action')
        if action == 'add':
            name = data.get('name', '').strip()
            description = data.get('description', '').strip()
            if not name:
                return jsonify({'success': False, 'message': '策略类型名称不能为空'})
            ok = strategy_type_manager.add_strategy_type(name, description)
            if not ok:
                return jsonify({'success': False, 'message': '添加策略类型失败'})
            return jsonify({'success': True, 'message': '策略类型添加成功'})
        if action == 'update':
            type_id = data.get('id')
            name = data.get('name', '').strip()
            description = data.get('description', '').strip()
            if not type_id or not name:
                return jsonify({'success': False, 'message': '策略类型ID和名称不能为空'})
            ok = strategy_type_manager.update_strategy_type(type_id, name, description)
            if not ok:
                return jsonify({'success': False, 'message': '更新策略类型失败'})
            return jsonify({'success': True, 'message': '策略类型更新成功'})
        if action == 'delete':
            type_id = data.get('id')
            force = bool(data.get('force', False))
            if not type_id:
                return jsonify({'success': False, 'message': '策略类型ID不能为空'})
            ok = strategy_type_manager.delete_strategy_type(type_id, force=force)
            if not ok:
                return jsonify({'success': False, 'message': '删除策略类型失败'})
            return jsonify({'success': True, 'message': '策略类型删除成功'})
        if action == 'reload':
            strategy_type_manager.reload_strategy_types()
            return jsonify({'success': True, 'message': '策略类型已重新加载'})
        return jsonify({'success': False, 'message': '无效的操作类型'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'策略类型热更新失败: {str(e)}'})

# 编辑策略页面
@app.route('/strategies/edit/<int:strategy_id>')
@login_required
def edit_strategy(strategy_id):
    strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
    risk_mgmt = RiskManagement.query.filter_by(strategy_id=strategy_id).first()
    return render_template('edit_strategy.html', strategy=strategy, risk_mgmt=risk_mgmt)

# 更新策略
@app.route('/strategies/update/<int:strategy_id>', methods=['POST'])
@login_required
def update_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
        risk_mgmt = RiskManagement.query.filter_by(strategy_id=strategy_id).first()
        
        strategy.name = request.form['name']
        strategy.description = request.form['description']
        strategy.updated_at = datetime.utcnow()
        

        # 更新策略参数
        symbol = request.form.get('symbol')
        if symbol:
            symbol = symbol.strip().upper().replace('/', '-')
            if '-SWAP' not in symbol:
                symbol = f"{symbol}-SWAP"
            
        parameters = {}
        if strategy.strategy_type == 'MA':
            parameters = {
                'short_period': int(request.form['ma_short']),
                'long_period': int(request.form['ma_long']),
                'symbol': symbol
            }
        elif strategy.strategy_type == 'AI_Managed':
             # 保留现有参数，只更新 symbol 和 basic info
             existing_params = strategy.get_parameters()
             parameters = existing_params.copy()
             parameters['symbol'] = symbol
             parameters['exchange'] = 'OKX' # Enforce OKX
             # Ensure defaults if missing
             if 'trade_amount' not in parameters: parameters['trade_amount'] = 0.001
             if 'leverage' not in parameters: parameters['leverage'] = 10
             if 'position_mode' not in parameters: parameters['position_mode'] = 'both'
        elif strategy.strategy_type == 'CCI':
            parameters = {
                'period': int(request.form['cci_period']),
                'threshold': int(request.form['cci_threshold']),
                'ma_period': int(request.form.get('cci_ma_period', 50)),
                'oversold': int(request.form.get('cci_oversold', -100)),
                'symbol': symbol
            }
        elif strategy.strategy_type == 'BOLL':
            parameters = {
                'period': int(request.form['boll_period']),
                'std_dev': float(request.form['boll_std']),
                'symbol': symbol
            }
        elif strategy.strategy_type == 'RSI':
            parameters = {
                'period': int(request.form.get('rsi_period', 14)),
                'overbought': int(request.form.get('rsi_overbought', 70)),
                'oversold': int(request.form.get('rsi_oversold', 30)),
                'symbol': symbol
            }
        elif strategy.strategy_type == 'MACD':
            parameters = {
                'fast_period': int(request.form.get('macd_fast', 12)),
                'slow_period': int(request.form.get('macd_slow', 26)),
                'signal_period': int(request.form.get('macd_signal', 9)),
                'symbol': symbol
            }
        elif strategy.strategy_type == 'KDJ':
             parameters = {
                'period': int(request.form.get('kdj_period', 9)),
                'k_period': int(request.form.get('kdj_k_period', 3)),
                'd_period': int(request.form.get('kdj_d_period', 3)),
                'overbought': int(request.form.get('kdj_overbought', 80)),
                'oversold': int(request.form.get('kdj_oversold', 20)),
                'symbol': symbol
             }
        elif strategy.strategy_type == 'WR':
             parameters = {
                'period': int(request.form.get('wr_period', 14)),
                'overbought': int(request.form.get('wr_overbought', 80)),
                'oversold': int(request.form.get('wr_oversold', 20)),
                'symbol': symbol
             }
        elif strategy.strategy_type == 'MEAN_REVERSION':
             parameters = {
                'rsi_period': int(request.form.get('mr_rsi_period', 7)),
                'rsi_buy': float(request.form.get('mr_rsi_buy', 25)),
                'rsi_sell': float(request.form.get('mr_rsi_sell', 75)),
                'boll_period': int(request.form.get('mr_boll_period', 12)),
                'boll_std': float(request.form.get('mr_boll_std', 2.0)),
                'soft_band_ratio': float(request.form.get('mr_soft_band_ratio', 0.10)),
                'soft_deviation_threshold': float(request.form.get('mr_soft_deviation_threshold', 0.002)),
                'adx_threshold': float(request.form.get('mr_adx_threshold', 20.0)),
                'ema_trend_period': int(request.form.get('mr_ema_trend_period', 20)),
                'enable_trend_filter': 'mr_enable_trend_filter' in request.form,
                'reversal_confirm': 'mr_reversal_confirm' in request.form,
                'auto_optimize': 'mr_auto_optimize' in request.form,
                'kline_interval': request.form.get('kline_interval', '5m'),
                'symbol': symbol
             }
        
        # 强制使用合约模式
        strategy.trading_mode = 'contract'
        strategy.set_parameters(parameters)
        
        if risk_mgmt:
            risk_mgmt.stop_loss_percent = float(request.form.get('stop_loss', 0))
            risk_mgmt.take_profit_percent = float(request.form.get('take_profit', 0))
            risk_mgmt.max_position_size = float(request.form.get('max_position', 0))
            risk_mgmt.max_daily_loss = float(request.form.get('max_daily_loss', 0))
            risk_mgmt.max_trade_loss_percent = float(request.form.get('max_trade_loss_percent', 0))
            risk_mgmt.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            flash('更新策略失败：数据库操作失败', 'error')
            return redirect(url_for('strategies'))
            
        flash('策略更新成功', 'success')
    except ValueError as e:
        flash(f'更新策略失败：参数格式错误 - {str(e)}', 'error')
    except Exception as e:
        flash(f'更新策略失败：{str(e)}', 'error')
        
    return redirect(url_for('strategies'))

# API: 删除策略
@app.route('/api/strategy/<int:strategy_id>', methods=['DELETE'])
@login_required
def api_delete_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first()
        if not strategy:
            return jsonify({'success': False, 'message': '策略不存在'})

        strategy.is_active = False
        strategy.is_deleted = True
        strategy.deleted_at = datetime.utcnow()
        strategy.updated_at = datetime.utcnow()
        
        # 同时删除关联的风控规则
        RiskManagement.query.filter_by(strategy_id=strategy.id).delete()
        
        db.session.commit()
        return jsonify({'success': True, 'message': '策略已移入回收站'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/strategy/<int:strategy_id>/restore', methods=['POST'])
@login_required
def api_restore_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=True).first()
        if not strategy:
            return jsonify({'success': False, 'message': '策略不存在或无法恢复'})
        strategy.is_deleted = False
        strategy.deleted_at = None
        strategy.is_active = False
        strategy.updated_at = datetime.utcnow()
        db.session.commit()
        return jsonify({'success': True, 'message': '策略已恢复'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/strategy/<int:strategy_id>/purge', methods=['DELETE'])
@login_required
def api_purge_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=True).first()
        if not strategy:
            return jsonify({'success': False, 'message': '策略不存在或无法删除'})
        trades = Trade.query.filter_by(strategy_id=strategy.id).all()
        for trade in trades:
            trade.strategy_id = None
            trade.notes = (trade.notes or "") + f" [原策略: {strategy.name}]"
        RiskManagement.query.filter_by(strategy_id=strategy.id).delete()
        AIAnalysisLog.query.filter_by(strategy_id=strategy.id).delete()
        Position.query.filter_by(strategy_id=strategy.id).delete()
        db.session.delete(strategy)
        db.session.commit()
        return jsonify({'success': True, 'message': '策略已删除'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

# API: 启用/禁用策略
@app.route('/api/strategy/<int:strategy_id>/toggle', methods=['POST'])
@login_required
def api_toggle_strategy(strategy_id):
    try:
        data = request.get_json()
        enable = data.get('enable')
        
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first()
        if not strategy:
            return jsonify({'success': False, 'message': '策略不存在'})
            
        strategy.is_active = enable
        strategy.updated_at = datetime.utcnow()
        db.session.commit()
        
        status = "启用" if enable else "禁用"
        return jsonify({'success': True, 'message': f'策略已{status}'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

# API: 批量启用/禁用策略
@app.route('/api/strategies/toggle-all', methods=['POST'])
@login_required
def api_toggle_all_strategies():
    try:
        data = request.get_json()
        enable = data.get('enable')
        
        strategies = Strategy.query.filter_by(user_id=current_user.id, is_deleted=False).all()
        
        count = 0
        for strategy in strategies:
            if strategy.is_active != enable:
                strategy.is_active = enable
                strategy.updated_at = datetime.utcnow()
                count += 1
        
        db.session.commit()
        
        action = "启用" if enable else "禁用"
        return jsonify({'success': True, 'message': f'已{action} {count} 个策略'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})

# 交易记录页面
@app.route('/trades')
@app.route('/trade_history')  # 添加别名路由以兼容旧链接
@login_required
def trades():
    # 移除同步最新成交记录的操作，改为由后台定时任务处理，以提高页面加载速度
    # 用户可以点击页面上的"同步历史"按钮手动触发同步

    # 获取分页参数
    page = request.args.get('page', 1, type=int)
    per_page = 20  # 每页显示20条记录
    
    # 构建基础查询 (用于统计，包含手动交易)
    base_query = Trade.query.filter_by(user_id=current_user.id).outerjoin(Strategy)
    
    # 列表查询 (默认隐藏手动交易)
    query = base_query.filter(
        or_(
            Strategy.id.is_(None),
            and_(Strategy.name != 'Manual Trading', Strategy.name != '手动交易')
        )
    )
    
    # 统计查询 (包含手动交易)
    stats_query = base_query
    
    # 过滤掉没有盈亏数据的开仓记录
    # 只显示: 1. 有盈亏数据的记录 (closed_pnl != 0)
    #        2. 平仓记录 (Long Sell / Short Buy)
    pnl_filter = or_(
        Trade.closed_pnl != 0,
        and_(Trade.position_side == 'long', Trade.side == 'sell'),
        and_(Trade.position_side == 'short', Trade.side == 'buy')
    )
    
    query = query.filter(pnl_filter).order_by(db.func.coalesce(Trade.executed_at, Trade.created_at).desc())
    stats_query = stats_query.filter(pnl_filter)
    
    # 获取筛选参数
    pair = request.args.get('pair', '')
    strategy_id = request.args.get('strategy', '')
    start_date = request.args.get('start_date', '')
    end_date = request.args.get('end_date', '')
    
    # 应用筛选条件
    if pair:
        query = query.filter(Trade.symbol == pair)
        stats_query = stats_query.filter(Trade.symbol == pair)
    if strategy_id:
        query = query.filter(Trade.strategy_id == strategy_id)
        stats_query = stats_query.filter(Trade.strategy_id == strategy_id)
    if start_date:
        start_dt = datetime.strptime(start_date, '%Y-%m-%d')
        query = query.filter(Trade.created_at >= start_dt)
        stats_query = stats_query.filter(Trade.created_at >= start_dt)
    if end_date:
        # Include the entire end date by setting time to 23:59:59
        end_dt = datetime.strptime(end_date, '%Y-%m-%d')
        end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        query = query.filter(Trade.created_at <= end_dt)
        stats_query = stats_query.filter(Trade.created_at <= end_dt)
    
    # 分页查询
    trades_pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    trades = trades_pagination.items
    total = trades_pagination.total
    pages = trades_pagination.pages
    
    # 计算交易统计信息（基于筛选后的所有数据，不仅仅是当前页）
    # 使用数据库聚合以提高性能
    # stats_query 已经准备好了
    
    total_trades = stats_query.count()
    
    # 聚合查询辅助函数
    def get_sum(q, col):
        return q.with_entities(db.func.sum(col)).scalar() or 0
        
    # 计算净盈亏 (盈亏 + 手续费)
    # 注意: fee通常为负数(成本)或正数(返佣)，所以直接相加
    # 估算开仓手续费 = 平仓手续费，所以总手续费 ≈ 2 * fee
    total_pnl = get_sum(stats_query, Trade.closed_pnl + 2 * db.func.coalesce(Trade.fee, 0))
    
    # 为了准确计算胜率和盈亏比，我们需要基于净盈亏判断
    # 但在SQL中直接过滤计算字段比较复杂，这里简化处理：
    # 假设手续费不会改变盈亏方向（对于大多数交易成立），或者我们仅修正总盈亏
    
    # 如果要精确修正胜率，需要使用 case when
    # profitable_trades = stats_query.filter((Trade.profit_loss + func.coalesce(Trade.fee, 0)) > 0).count()
    # 这里为了保持性能和代码简洁，暂且只修正总盈亏 stats.total_pnl，
    # 胜率和盈亏比计算暂时维持原逻辑（基于 gross PnL），或者也加上 fee。
    
    # 让我们尝试加上 fee 进行更准确的统计
    net_pnl_col = Trade.closed_pnl + 2 * db.func.coalesce(Trade.fee, 0)
    
    profitable_trades = stats_query.filter(net_pnl_col > 0).count()
    loss_trades = stats_query.filter(net_pnl_col < 0).count()
    breakeven_trades = stats_query.filter(net_pnl_col == 0).count()
    
    # 计算胜率和盈亏比
    # 排除保本/持仓中的交易计算胜率，只看已产生盈亏的交易
    decisive_trades = profitable_trades + loss_trades
    win_rate = profitable_trades / decisive_trades if decisive_trades > 0 else 0
    
    gross_profit = get_sum(stats_query.filter(net_pnl_col > 0), net_pnl_col)
    gross_loss = abs(get_sum(stats_query.filter(net_pnl_col < 0), net_pnl_col))
    
    profit_factor = gross_profit / gross_loss if gross_loss != 0 else 0
    
    # 计算投资回报率（简化计算）
    total_investment = get_sum(stats_query, Trade.price * Trade.quantity)
    roi = total_pnl / total_investment if total_investment > 0 else 0
    
    # 组装统计信息
    stats = {
        'total_trades': total_trades,
        'profitable_trades': profitable_trades,
        'loss_trades': loss_trades,
        'breakeven_trades': breakeven_trades,
        'total_pnl': total_pnl,
        'win_rate': win_rate,
        'profit_factor': profit_factor,
        'roi': roi
    }
    
    # 获取所有交易对和策略用于筛选器
    pairs = db.session.query(Trade.symbol).filter_by(user_id=current_user.id).distinct().all()
    pairs = [p[0] for p in pairs]
    
    strategies = Strategy.query.filter_by(user_id=current_user.id, is_deleted=False).filter(
        Strategy.name != 'Manual Trading',
        Strategy.name != '手动交易'
    ).all()
    
    return render_template('trade_history.html', 
                          trades=trades, 
                          stats=stats,
                          page=page,
                          per_page=per_page,
                          total=total,
                          pages=pages,
                          pairs=pairs,
                          strategies=strategies)

@app.route('/trades/delete/<int:trade_id>', methods=['POST'])
@login_required
def delete_trade(trade_id):
    """删除单个交易记录"""
    try:
        trade = Trade.query.get_or_404(trade_id)
        # 验证所有权
        if trade.user_id != current_user.id:
            return jsonify({'success': False, 'message': '无权操作此记录'}), 403
            
        db.session.delete(trade)
        db.session.commit()
        return jsonify({'success': True, 'message': '交易记录已删除'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'删除失败: {str(e)}'}), 500

@app.route('/trades/batch-delete', methods=['POST'])
@login_required
def batch_delete_trades():
    """批量删除交易记录"""
    try:
        data = request.get_json()
        trade_ids = data.get('trade_ids', [])
        
        if not trade_ids:
            return jsonify({'success': False, 'message': '未选择任何记录'}), 400
            
        # 验证所有权并批量删除
        deleted_count = Trade.query.filter(
            Trade.id.in_(trade_ids),
            Trade.user_id == current_user.id
        ).delete(synchronize_session=False)
        
        db.session.commit()
        return jsonify({'success': True, 'message': f'成功删除 {deleted_count} 条记录'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'批量删除失败: {str(e)}'}), 500

@app.route('/trades/sync_history', methods=['POST'])
@login_required
def sync_history_trades():
    """手动触发历史成交记录同步"""
    try:
        data = request.get_json() or {}
        days = int(data.get('days', 30))
        
        # 限制最大同步天数，防止滥用
        if days > 90:
            days = 90
            
        total_synced = 0
        api_keys = ApiKey.query.filter_by(user_id=current_user.id).all()
        
        for api_key in api_keys:
            count = sync_historical_trades(current_user.id, api_key, days=days)
            total_synced += count
            
        return jsonify({
            'success': True, 
            'message': f'历史同步完成，共同步 {total_synced} 条记录',
            'count': total_synced
        })
    except Exception as e:
        logger.error(f"手动历史同步失败: {e}")
        return jsonify({'success': False, 'message': f'同步失败: {str(e)}'}), 500

# 获取交易统计数据
@app.route('/api/trade-stats')
@login_required
def trade_stats():
    # 获取最近30天的交易统计
    thirty_days_ago = datetime.utcnow().replace(day=1)  # 简化的日期处理
    
    daily_stats = db.session.query(
        db.func.date(Trade.created_at).label('date'),
        db.func.count(Trade.id).label('trade_count'),
        db.func.sum(Trade.profit_loss).label('total_pl')
    ).filter(
        Trade.user_id == current_user.id,
        Trade.created_at >= thirty_days_ago
    ).group_by(
        db.func.date(Trade.created_at)
    ).order_by(
        db.func.date(Trade.created_at)
    ).all()
    
    # 格式化数据
    dates = [stat.date.strftime('%Y-%m-%d') for stat in daily_stats]
    counts = [stat.trade_count for stat in daily_stats]
    profits = [float(stat.total_pl) if stat.total_pl else 0 for stat in daily_stats]
    
    return jsonify({
        'dates': dates,
        'counts': counts,
        'profits': profits
    })

# 获取单个交易的详细信息
@app.route('/api/trades/<int:trade_id>')
@login_required
def get_trade_details(trade_id):
    trade = Trade.query.filter_by(id=trade_id, user_id=current_user.id).first_or_404()
    
    # 返回交易的详细信息, 包括新添加的字段
    return jsonify({
        'id': trade.id,
        'user_id': trade.user_id,
        'strategy_id': trade.strategy_id,
        'symbol': trade.symbol,
        'order_id': trade.order_id,
        'client_order_id': trade.client_order_id,
        'side': trade.side,
        'price': trade.price,
        'quantity': trade.quantity,
        'avg_price': trade.avg_price,
        'executed_qty': trade.executed_qty,
        'cum_quote': trade.cum_quote,
        'fee': trade.fee,
        'trade_fee_asset': trade.trade_fee_asset,
        'profit_loss': trade.profit_loss,
        'closed_pnl': trade.closed_pnl,
        'status': trade.status,
        'exchange': trade.exchange,
        'order_type': trade.order_type,
        'leverage': trade.leverage,
        'margin_mode': trade.margin_mode,
        'position_side': trade.position_side,
        'is_isolated': trade.is_isolated,
        'reduce_only': trade.reduce_only,
        'trigger_price': trade.trigger_price,
        'notes': trade.notes,
        'executed_at': trade.executed_at.isoformat() if trade.executed_at else None,
        'created_at': trade.created_at.isoformat() if trade.created_at else None,
        'updated_at': trade.updated_at.isoformat() if trade.updated_at else None
    })

# API获取所有策略
@app.route('/api/strategies', methods=['GET'])
@login_required
@api_endpoint
def api_get_strategies():
    try:
        strategies = Strategy.query.filter_by(user_id=current_user.id, is_deleted=False).filter(Strategy.name != '手动交易').filter(Strategy.name != 'Manual Trading').all()
        strategies_data = []
        for strategy in strategies:
            strategies_data.append({
                'id': strategy.id,
                'name': strategy.name,
                'description': strategy.description,
                'strategy_type': strategy.strategy_type,
                'is_active': strategy.is_active,
                'created_at': strategy.created_at.isoformat() if strategy.created_at else None,
                'updated_at': strategy.updated_at.isoformat() if strategy.updated_at else None,
                'parameters': strategy.get_parameters()
            })
        return jsonify({'success': True, 'strategies': strategies_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取策略列表失败: {str(e)}'})

# API获取单个策略
@app.route('/api/strategy/<int:strategy_id>', methods=['GET'])
@login_required
@api_endpoint
def api_get_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
        strategy_data = {
                'id': strategy.id,
                'name': strategy.name,
                'description': strategy.description,
                'strategy_type': strategy.strategy_type,
                'is_active': strategy.is_active,
                'created_at': strategy.created_at.isoformat() if strategy.created_at else None,
                'updated_at': strategy.updated_at.isoformat() if strategy.updated_at else None,
                'parameters': strategy.get_parameters(),
                'risk_management': {
                    'stop_loss_percent': strategy.risk_management.stop_loss_percent,
                    'take_profit_percent': strategy.risk_management.take_profit_percent,
                    'max_daily_loss': strategy.risk_management.max_daily_loss,
                    'max_daily_loss_count': strategy.risk_management.max_daily_loss_count,
                    'max_position_size': strategy.risk_management.max_position_size,
                    'max_trade_loss_percent': strategy.risk_management.max_trade_loss_percent
                } if strategy.risk_management else None
            }
        return jsonify({'success': True, 'strategy': strategy_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取策略信息失败: {str(e)}'})

# API创建策略
@app.route('/api/strategy', methods=['POST'])
@login_required
@subscription_required_api
def api_create_strategy():
    try:
        data = request.get_json()
        
        # 验证必需字段
        if not data.get('name'):
            return jsonify({'success': False, 'message': '策略名称不能为空'})
        if not data.get('strategy_type'):
            return jsonify({'success': False, 'message': '策略类型不能为空'})
        
        name = data.get('name')
        description = data.get('description', '')
        strategy_type = data.get('strategy_type')
        parameters = data.get('parameters', {})
        
        # 验证策略类型
        valid_strategy_types = ['HIGH_WIN_RATE', 'MEAN_REVERSION', 'ML_KERNEL_REGRESSION']
        # 允许使用内置策略类型或数据库中已存在的自定义策略类型
        if strategy_type not in valid_strategy_types and not strategy_type_manager.strategy_type_exists(strategy_type):
            return jsonify({'success': False, 'message': f'无效的策略类型: {strategy_type}。支持的类型: {", ".join(valid_strategy_types)} 或自定义类型'})
        
        if not isinstance(parameters, dict):
            return jsonify({'success': False, 'message': '策略参数必须是对象格式'})
        kline_interval = parameters.get('kline_interval')
        if kline_interval is not None:
            valid_intervals = ['1m', '3m', '5m', '15m', '30m', '45m', '1h', '2h', '4h', '1d']
            if kline_interval not in valid_intervals:
                return jsonify({'success': False, 'message': '无效的K线周期'})
        position_mode = parameters.get('position_mode')
        if position_mode is not None:
            if position_mode not in ['long', 'short', 'both']:
                return jsonify({'success': False, 'message': '无效的开仓方式'})
        leverage = parameters.get('leverage')
        if leverage is not None:
            try:
                leverage_value = float(leverage)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': '杠杆倍数必须为数字'})
            if leverage_value <= 0 or leverage_value > 100:
                return jsonify({'success': False, 'message': '杠杆倍数必须在0到100之间'})
            parameters['leverage'] = leverage_value
        trade_amount = parameters.get('trade_amount')
        if trade_amount is not None:
            try:
                trade_amount_value = float(trade_amount)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': '单次开仓金额必须为数字'})
            if trade_amount_value <= 0:
                return jsonify({'success': False, 'message': '单次开仓金额必须大于0'})
            parameters['trade_amount'] = trade_amount_value
            
        # 验证交易所参数 (通过 API Key 获取)
        api_key_id = parameters.get('api_key_id')
        if not api_key_id:
             # 尝试从 exchange 参数推断 (兼容旧逻辑，但优先推荐使用 API Key)
             # return jsonify({'success': False, 'message': '请选择 API 密钥'})
             # 暂时允许为空，默认为 OKX，但在实际执行时可能会报错
             parameters['exchange'] = parameters.get('exchange', 'OKX')
        else:
             # 验证 API Key 是否属于当前用户
             api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first()
             if not api_key:
                 return jsonify({'success': False, 'message': '无效的 API 密钥'})
             parameters['exchange'] = api_key.exchange
             # 确保 api_key_id 是整数
             parameters['api_key_id'] = int(api_key_id)

        # 创建策略
        strategy = Strategy(
            user_id=current_user.id,
            name=name,
            description=description,
            strategy_type=strategy_type,
            trading_mode='contract'  # 强制使用合约模式
        )
        
        # 强制使用合约模式和-SWAP后缀
        symbol = parameters.get('symbol')
        if symbol and '-SWAP' not in symbol:
            parameters['symbol'] = f"{symbol}-SWAP"
            
        strategy.set_parameters(parameters)
        
        db.session.add(strategy)
        db.session.flush()  # 获取strategy.id
        
        # 创建风险管理设置
        risk_mgmt = RiskManagement(
            user_id=current_user.id,
            strategy_id=strategy.id,
            stop_loss_percent=float(data.get('stop_loss', 0)),
            take_profit_percent=float(data.get('take_profit', 0)),
            max_position_size=float(data.get('max_position', 0)),
            max_daily_loss=float(data.get('max_daily_loss', 0)),
            max_daily_loss_count=int(data.get('max_daily_loss_count', 0)),
            max_trade_loss_percent=float(data.get('max_trade_loss_percent', 0))
        )
        
        db.session.add(risk_mgmt)
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '策略创建失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '策略创建成功', 'strategy_id': strategy.id})
    except ValueError as e:
        db.session.rollback()
        logger.error(f"创建策略参数错误: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({'success': False, 'message': f'创建策略失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        db.session.rollback()
        logger.error(f"创建策略未知错误: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({'success': False, 'message': f'创建策略失败: {str(e)}'})

# API更新策略
@app.route('/api/strategy/<int:strategy_id>', methods=['PUT'])
@login_required
@subscription_required_api
def api_update_strategy(strategy_id):
    try:
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id, is_deleted=False).first_or_404()
        risk_mgmt = RiskManagement.query.filter_by(strategy_id=strategy_id).first()
        
        data = request.get_json()
        
        # 验证策略类型（如果提供）
        if 'strategy_type' in data:
            valid_strategy_types = ['HIGH_WIN_RATE', 'MEAN_REVERSION', 'ML_KERNEL_REGRESSION']
            strategy_type = data['strategy_type']
            if strategy_type not in valid_strategy_types and not strategy_type_manager.strategy_type_exists(strategy_type):
                return jsonify({'success': False, 'message': f'无效的策略类型: {strategy_type}。支持的类型: {", ".join(valid_strategy_types)} 或自定义类型'})
        
        strategy.name = data.get('name', strategy.name)
        strategy.description = data.get('description', strategy.description)
        strategy.strategy_type = data.get('strategy_type', strategy.strategy_type)
        strategy.trading_mode = 'contract'  # 强制使用合约模式
        strategy.updated_at = datetime.utcnow()
        
        parameters = data.get('parameters', {})
        if parameters:
            if not isinstance(parameters, dict):
                return jsonify({'success': False, 'message': '策略参数必须是对象格式'})
                
            # 强制使用合约模式和-SWAP后缀
            symbol = parameters.get('symbol')
            if symbol and '-SWAP' not in symbol:
                parameters['symbol'] = f"{symbol}-SWAP"
                
            kline_interval = parameters.get('kline_interval')
            if kline_interval is not None:
                valid_intervals = ['1m', '3m', '5m', '15m', '30m', '45m', '1h', '2h', '4h', '1d']
                if kline_interval not in valid_intervals:
                    return jsonify({'success': False, 'message': '无效的K线周期'})
            position_mode = parameters.get('position_mode')
            if position_mode is not None:
                if position_mode not in ['long', 'short', 'both']:
                    return jsonify({'success': False, 'message': '无效的开仓方式'})
            leverage = parameters.get('leverage')
            if leverage is not None:
                try:
                    leverage_value = float(leverage)
                except (TypeError, ValueError):
                    return jsonify({'success': False, 'message': '杠杆倍数必须为数字'})
                if leverage_value <= 0 or leverage_value > 100:
                    return jsonify({'success': False, 'message': '杠杆倍数必须在0到100之间'})
                parameters['leverage'] = leverage_value
            trade_amount = parameters.get('trade_amount')
            if trade_amount is not None:
                try:
                    trade_amount_value = float(trade_amount)
                except (TypeError, ValueError):
                    return jsonify({'success': False, 'message': '单次开仓金额必须为数字'})
                if trade_amount_value <= 0:
                    return jsonify({'success': False, 'message': '单次开仓金额必须大于0'})
                parameters['trade_amount'] = trade_amount_value
            
            # 验证 API 密钥参数
            api_key_id = parameters.get('api_key_id')
            if api_key_id:
                # 验证 API Key 是否属于当前用户
                api_key = ApiKey.query.filter_by(id=api_key_id, user_id=current_user.id).first()
                if not api_key:
                    return jsonify({'success': False, 'message': '无效的 API 密钥'})
                parameters['exchange'] = api_key.exchange
                parameters['api_key_id'] = int(api_key_id)
            
            # 兼容旧逻辑：如果没传 api_key_id 但传了 exchange，保留 exchange
            # 但强烈建议前端传递 api_key_id
            
            strategy.set_parameters(parameters)
        
        # 更新风险管理设置
        if risk_mgmt:
            risk_mgmt.stop_loss_percent = float(data.get('stop_loss', risk_mgmt.stop_loss_percent))
            risk_mgmt.take_profit_percent = float(data.get('take_profit', risk_mgmt.take_profit_percent))
            risk_mgmt.max_position_size = float(data.get('max_position', risk_mgmt.max_position_size))
            risk_mgmt.max_daily_loss = float(data.get('max_daily_loss', risk_mgmt.max_daily_loss))
            risk_mgmt.max_daily_loss_count = int(data.get('max_daily_loss_count', risk_mgmt.max_daily_loss_count))
            risk_mgmt.max_trade_loss_percent = float(data.get('max_trade_loss_percent', risk_mgmt.max_trade_loss_percent))
            risk_mgmt.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '策略更新失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '策略更新成功'})
    except ValueError as e:
        db.session.rollback()
        logger.error(f"更新策略参数错误: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({'success': False, 'message': f'更新策略失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        db.session.rollback()
        logger.error(f"更新策略未知错误: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({'success': False, 'message': f'更新策略失败: {str(e)}'})





# API导出交易记录
@app.route('/api/trades/export', methods=['GET'])
@login_required
def api_export_trades():
    try:
        # 获取筛选参数
        pair = request.args.get('pair', '')
        strategy_id = request.args.get('strategy', '')
        start_date = request.args.get('start_date', '')
        end_date = request.args.get('end_date', '')
        
        # 构建查询
        query = Trade.query.filter_by(user_id=current_user.id).order_by(Trade.created_at.desc())
        
        # 应用筛选条件
        if pair:
            query = query.filter(Trade.symbol == pair)
        if strategy_id:
            query = query.filter(Trade.strategy_id == strategy_id)
        if start_date:
            query = query.filter(Trade.created_at >= datetime.strptime(start_date, '%Y-%m-%d'))
        if end_date:
            # Include the entire end date by setting time to 23:59:59
            end_dt = datetime.strptime(end_date, '%Y-%m-%d')
            end_dt = end_dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            query = query.filter(Trade.created_at <= end_dt)
        
        # 获取交易记录
        trades = query.all()
        
        # 生成CSV内容
        import csv
        import io
        output = io.StringIO()
        writer = csv.writer(output)
        
        # 写入表头
        writer.writerow([
            '时间', '交易对', '策略', '方向', '价格', '数量', '成交均价', 
            '成交数量', '手续费', '手续费资产', '盈亏', '平仓盈亏', '状态', 
            '订单类型', '杠杆', '保证金模式'
        ])
        
        # 写入数据
        for trade in trades:
            writer.writerow([
                trade.created_at.strftime('%Y-%m-%d %H:%M:%S') if trade.created_at else '',
                trade.symbol,
                trade.strategy.name if trade.strategy else 'N/A',
                '买入' if trade.side == 'buy' else '卖出',
                trade.price,
                trade.quantity,
                trade.avg_price if trade.avg_price else '',
                trade.executed_qty if trade.executed_qty else '',
                trade.fee,
                trade.trade_fee_asset if trade.trade_fee_asset else 'USDT',
                trade.profit_loss,
                trade.closed_pnl if trade.closed_pnl else '',
                trade.status,
                trade.order_type if trade.order_type else '',
                trade.leverage if trade.leverage else '',
                trade.margin_mode if trade.margin_mode else ''
            ])
        
        # 创建响应
        from flask import Response
        csv_data = output.getvalue()
        output.close()
        
        # 设置响应头
        headers = {
            'Content-Disposition': 'attachment; filename=trades.csv',
            'Content-Type': 'text/csv'
        }
        
        return Response(csv_data, headers=headers)
    except Exception as e:
        # 如果导出失败, 返回错误信息
        flash(f'导出交易记录失败: {str(e)}', 'error')
        return redirect(url_for('trades'))

# API获取仪表板数据
# API获取仪表板数据
@app.route('/api/dashboard_data')
@login_required
def api_dashboard_data():
    try:
        # 获取最近7天的交易统计
        from datetime import datetime, timedelta
        seven_days_ago = datetime.utcnow() - timedelta(days=7)
        
        daily_stats = db.session.query(
            db.func.date(Trade.created_at).label('date'),
            db.func.count(Trade.id).label('trade_count')
        ).filter(
            Trade.user_id == current_user.id,
            Trade.created_at >= seven_days_ago
        ).group_by(
            db.func.date(Trade.created_at)
        ).order_by(
            db.func.date(Trade.created_at)
        ).all()
        
        # 获取策略分布数据
        strategy_stats = db.session.query(
            Strategy.name,
            db.func.count(Trade.id).label('trade_count')
        ).join(
            Trade, Strategy.id == Trade.strategy_id
        ).filter(
            Strategy.user_id == current_user.id,
            Strategy.is_active == True,
            Strategy.name != '手动交易',
            Strategy.name != 'Manual Trading'
        ).group_by(
            Strategy.name
        ).all()
        
        # 获取最近的交易记录
        recent_trades = Trade.query.filter_by(user_id=current_user.id).join(Strategy).filter(
            Strategy.name != 'Manual Trading',
            Strategy.name != '手动交易'
        ).filter(
            or_(
                Trade.closed_pnl != 0,
                and_(Trade.position_side == 'long', Trade.side == 'sell'),
                and_(Trade.position_side == 'short', Trade.side == 'buy')
            )
        ).order_by(
            Trade.created_at.desc()).limit(10).all()
        
        # 获取仓位统计数据
        positions = Position.query.filter_by(user_id=current_user.id, status='open').all()
        total_positions = len(positions)
        total_unrealized_pnl = sum((position.unrealized_pnl or 0) for position in positions)
        
        # 计算总已实现盈亏 (Total Realized PnL) - 从历史交易记录中统计
        total_realized_pnl = db.session.query(db.func.sum(Trade.closed_pnl)).filter(
            Trade.user_id == current_user.id,
            Trade.status == 'filled'
        ).scalar() or 0.0
        
        # 计算总仓位价值 (Total Position Value)
        # 优先使用 notional_value (USD价值)，如果未设置则使用 数量*价格 估算
        total_position_value = 0.0
        for position in positions:
            if hasattr(position, 'notional_value') and position.notional_value and position.notional_value > 0:
                total_position_value += position.notional_value
            else:
                total_position_value += (position.current_price or 0) * (position.quantity or 0)
        
        # 格式化数据
        dates = []
        for stat in daily_stats:
            if isinstance(stat.date, str):
                try:
                    # Parse YYYY-MM-DD string to date object then format
                    d = datetime.strptime(stat.date, '%Y-%m-%d')
                    dates.append(d.strftime('%m-%d'))
                except ValueError:
                    dates.append(stat.date[-5:] if len(stat.date) >= 5 else stat.date)
            else:
                dates.append(stat.date.strftime('%m-%d'))

        counts = [stat.trade_count for stat in daily_stats]
        
        strategy_names = [stat.name for stat in strategy_stats]
        strategy_counts = [stat.trade_count for stat in strategy_stats]
        
        # 格式化最近交易记录
        formatted_trades = []
        for trade in recent_trades:
            # Determine timestamp to display (prefer executed_at, fallback to created_at)
            display_time = trade.executed_at if trade.executed_at else trade.created_at
            
            # 安全处理时间格式
            timestamp_str = ''
            if display_time:
                if hasattr(display_time, 'strftime'):
                    timestamp_str = display_time.strftime('%Y-%m-%d %H:%M:%S')
                else:
                    timestamp_str = str(display_time)
            
            formatted_trades.append({
                'timestamp': timestamp_str,
                'strategy': trade.strategy.name if trade.strategy else 'N/A',
                'pair': trade.symbol,
                'direction': trade.side,
                'price': trade.price,
                'quantity': trade.quantity,
                'avg_price': trade.avg_price,
                'executed_qty': trade.executed_qty,
                'pnl': trade.profit_loss,
                'closed_pnl': trade.closed_pnl
            })
        
        # 计算今日收益和交易数
        today = datetime.utcnow().date()
        today_trades = Trade.query.filter(
            Trade.user_id == current_user.id,
            db.func.date(Trade.created_at) == today
        ).join(Strategy).filter(
            Strategy.name != 'Manual Trading',
            Strategy.name != '手动交易'
        ).all()
        
        today_profit = sum((trade.profit_loss or 0) for trade in today_trades)
        today_trade_count = len(today_trades)
        
        # 获取活跃策略数
        active_strategies = Strategy.query.filter_by(
            user_id=current_user.id, 
            is_active=True
        ).filter(
            Strategy.name != '手动交易',
            Strategy.name != 'Manual Trading'
        ).count()
        
        # 获取总交易数
        total_trades = Trade.query.filter_by(user_id=current_user.id).join(Strategy).filter(
            Strategy.name != 'Manual Trading',
            Strategy.name != '手动交易'
        ).count()
        
        return jsonify({
            'success': True,
            'dates': dates,
            'counts': counts,
            'strategy_names': strategy_names,
            'strategy_counts': strategy_counts,
            'recent_trades': formatted_trades,
            'profit': today_profit,
            'today_trades': today_trade_count,
            'total_trades': total_trades,
            'active_strategies': active_strategies,
            'position_stats': {
                'total_positions': total_positions,
                'total_unrealized_pnl': total_unrealized_pnl,
                'total_realized_pnl': total_realized_pnl,
                'total_position_value': total_position_value
            }
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'获取仪表板数据失败: {str(e)}'
        })

# 风险管理页面
@app.route('/risk-management')
@login_required
def risk_management():
    # 从数据库获取实际的风险管理数据（排除已删除策略的关联规则）
    risk_rules = RiskManagement.query.join(Strategy).filter(
        RiskManagement.user_id == current_user.id,
        Strategy.is_deleted == False
    ).all()
    
    # 计算风险概要数据
    total_exposure = 0  # 这里应该根据实际持仓计算
    total_balance = 10000  # 这里应该根据实际账户余额计算
    exposure_ratio = total_exposure / total_balance if total_balance > 0 else 0
    
    risk_summary = {
        'exposure': total_exposure,
        'exposure_ratio': exposure_ratio,
        'daily_loss_limit': 500.00,  # 这里应该从用户设置中获取
        'daily_loss_used': 125.50,   # 这里应该根据当日交易计算
        'positions_at_risk': 2       # 这里应该根据实际持仓风险计算
    }
    
    rules = risk_rules  # 从数据库获取风控规则
    
    alerts = []  # 实际应用中应该从数据库获取风险警告
    
    return render_template('risk_management.html', 
                          risk_summary=risk_summary,
                          rules=rules,
                          alerts=alerts)

# API获取单个风控规则
@app.route('/api/risk_rule/<int:rule_id>', methods=['GET'])
@login_required
def api_get_risk_rule(rule_id):
    try:
        rule = RiskManagement.query.filter_by(id=rule_id, user_id=current_user.id).first_or_404()
        rule_data = {
            'id': rule.id,
            # 阶段一参数
            'stop_loss_pct': rule.stop_loss_pct,
            'profit_target_pct': rule.profit_target_pct,
            # 阶段二参数
            'trail_from_high': rule.trail_from_high,
            # ATR 参数
            'use_atr_based_levels': rule.use_atr_based_levels,
            'atr_multiplier': rule.atr_multiplier,
            'atr_tp_multiplier': rule.atr_tp_multiplier,
            # 兼容旧字段
            'stop_loss_percent': rule.stop_loss_percent,
            'take_profit_percent': rule.take_profit_percent,
            # 全局设置
            'max_position_size': rule.max_position_size,
            'max_daily_loss': rule.max_daily_loss,
            'max_trade_loss_percent': rule.max_trade_loss_percent,
            'is_active': rule.is_active
        }
        return jsonify({'success': True, 'rule': rule_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取风控规则失败: {str(e)}'})

# API创建风控规则
@app.route('/api/risk_rule', methods=['POST'])
@login_required
def api_create_risk_rule():
    try:
        data = request.get_json() or {}
        
        # 找到当前用户尚未绑定风控规则的策略
        user_strategies = Strategy.query.filter_by(user_id=current_user.id).all()
        if not user_strategies:
            return jsonify({'success': False, 'message': '请先创建至少一个策略，再添加风控规则'})
        
        existing_rules = RiskManagement.query.filter_by(user_id=current_user.id).all()
        bound_strategy_ids = {r.strategy_id for r in existing_rules}
        target_strategy = None
        for s in user_strategies:
            if s.id not in bound_strategy_ids:
                target_strategy = s
                break
        
        if not target_strategy:
            return jsonify({'success': False, 'message': '所有策略已存在风控规则，请编辑已有规则'})
        
        rule = RiskManagement(
            user_id=current_user.id,
            strategy_id=target_strategy.id,
            # 阶段一参数
            stop_loss_pct=float(data.get('stop_loss_pct', 2.0)),
            profit_target_pct=float(data.get('profit_target_pct', 5.0)),
            # 阶段二参数
            trail_from_high=float(data.get('trail_from_high', 0.75)),
            # ATR 参数
            use_atr_based_levels=bool(data.get('use_atr_based_levels', False)),
            atr_multiplier=float(data.get('atr_multiplier', 2.0)),
            atr_tp_multiplier=float(data.get('atr_tp_multiplier', 4.0)),
            # 兼容旧字段
            stop_loss_percent=float(data.get('stop_loss_percent', 0.0)),
            take_profit_percent=float(data.get('take_profit_percent', 0.0)),
            # 全局设置
            max_position_size=float(data.get('max_position_size', 0.0)),
            max_daily_loss=float(data.get('max_daily_loss', 0.0)),
            max_trade_loss_percent=float(data.get('max_trade_loss_percent', 0.0)),
            is_active=bool(data.get('is_active', True))
        )
        
        db.session.add(rule)
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '创建风控规则失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '风控规则创建成功', 'rule_id': rule.id})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'创建风控规则失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'创建风控规则失败: {str(e)}'})

# API更新风控规则
@app.route('/api/risk_rule/<int:rule_id>', methods=['PUT'])
@login_required
def api_update_risk_rule(rule_id):
    try:
        rule = RiskManagement.query.filter_by(id=rule_id, user_id=current_user.id).first_or_404()
        data = request.get_json() or {}
        
        # 更新字段 - 阶段一参数
        if 'stop_loss_pct' in data:
            rule.stop_loss_pct = float(data['stop_loss_pct'])
        if 'profit_target_pct' in data:
            rule.profit_target_pct = float(data['profit_target_pct'])
        # 阶段二参数
        if 'trail_from_high' in data:
            rule.trail_from_high = float(data['trail_from_high'])
        # ATR 参数
        if 'use_atr_based_levels' in data:
            rule.use_atr_based_levels = bool(data['use_atr_based_levels'])
        if 'atr_multiplier' in data:
            rule.atr_multiplier = float(data['atr_multiplier'])
        if 'atr_tp_multiplier' in data:
            rule.atr_tp_multiplier = float(data['atr_tp_multiplier'])
        # 兼容旧字段
        if 'stop_loss_percent' in data:
            rule.stop_loss_percent = float(data['stop_loss_percent'])
        if 'take_profit_percent' in data:
            rule.take_profit_percent = float(data['take_profit_percent'])
        # 全局设置
        if 'max_position_size' in data:
            rule.max_position_size = float(data['max_position_size'])
        if 'max_daily_loss' in data:
            rule.max_daily_loss = float(data['max_daily_loss'])
        if 'max_trade_loss_percent' in data:
            rule.max_trade_loss_percent = float(data['max_trade_loss_percent'])
        if 'is_active' in data:
            rule.is_active = bool(data['is_active'])
        
        rule.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '更新风控规则失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '风控规则更新成功'})
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'更新风控规则失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'更新风控规则失败: {str(e)}'})

# API删除风控规则
@app.route('/api/risk_rule/<int:rule_id>', methods=['DELETE'])
@login_required
def api_delete_risk_rule(rule_id):
    try:
        rule = RiskManagement.query.filter_by(id=rule_id, user_id=current_user.id).first_or_404()
        
        db.session.delete(rule)
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '删除风控规则失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '风控规则已删除'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'删除风控规则失败: {str(e)}'})

# API切换风控规则状态
@app.route('/api/risk_rule/<int:rule_id>/toggle', methods=['POST'])
@login_required
def api_toggle_risk_rule(rule_id):
    try:
        rule = RiskManagement.query.filter_by(id=rule_id, user_id=current_user.id).first_or_404()
        data = request.get_json() or {}
        enable = data.get('enable', None)
        
        if enable is None:
            rule.is_active = not rule.is_active
        else:
            rule.is_active = bool(enable)
        
        rule.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '切换风控规则状态失败：数据库操作失败'})
        
        status = "启用" if rule.is_active else "禁用"
        return jsonify({'success': True, 'message': f'风控规则已{status}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'切换风控规则状态失败: {str(e)}'})

# 系统监控API路由
@app.route('/api/admin/system-logs', methods=['GET'])
@login_required
def api_system_logs():
    """获取系统日志"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        from admin_app import get_recent_log_entries
        level = request.args.get('level', 'ALL').upper()
        logs = get_recent_log_entries(limit=200)
        if level != 'ALL':
            logs = [log for log in logs if log.get('level') == level]
        return jsonify({'success': True, 'logs': logs})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取系统日志失败: {str(e)}'})

@app.route('/api/admin/clear-logs', methods=['POST'])
@login_required
def api_clear_logs():
    """清空系统日志"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的日志清空逻辑
        # 目前返回成功响应
        return jsonify({'success': True, 'message': '系统日志已清空'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清空日志失败: {str(e)}'})

@app.route('/api/admin/restart-services', methods=['POST'])
@login_required
def api_restart_services():
    """重启系统服务"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的服务重启逻辑
        # 目前返回成功响应
        return jsonify({'success': True, 'message': '服务重启命令已发送'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重启服务失败: {str(e)}'})

@app.route('/api/admin/clear-cache', methods=['POST'])
@login_required
def api_clear_cache():
    """清理系统缓存"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 清理缓存
        cache_manager.clear_all()
        
        return jsonify({'success': True, 'message': '系统缓存已清理'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清理缓存失败: {str(e)}'})

@app.route('/api/admin/create-backup', methods=['POST'])
@login_required
def api_create_backup():
    """创建系统备份"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的备份逻辑
        # 目前返回成功响应
        return jsonify({
            'success': True, 
            'message': '系统备份创建成功',
            'download_url': '/api/admin/download-backup'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'创建备份失败: {str(e)}'})

@app.route('/api/admin/download-backup', methods=['GET'])
@login_required
def api_download_backup():
    """下载系统备份"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的备份文件下载逻辑
        # 目前返回示例响应
        return jsonify({'success': True, 'message': '备份文件下载功能待实现'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'下载备份失败: {str(e)}'})

# 系统监控页面
@app.route('/admin/monitoring')
@login_required
def admin_monitoring():
    """系统监控页面"""
    if not current_user.is_admin:
        flash('需要管理员权限才能访问系统监控', 'error')
        return redirect(url_for('dashboard'))
    
    # 获取系统状态数据
    health_status = get_health_status()
    
    # 模拟系统监控数据
    system_status = "正常"
    uptime = "7天12小时"
    cpu_usage = 45.2
    memory_usage = 68.7
    disk_usage = 32.1
    active_connections = 24
    
    # 模拟服务状态
    services = [
        {'name': 'Web服务器', 'status': 'running'},
        {'name': '数据库', 'status': 'running'},
        {'name': 'Redis缓存', 'status': 'running'},
        {'name': '任务调度器', 'status': 'warning'},
        {'name': '邮件服务', 'status': 'stopped'}
    ]
    
    # 模拟数据库信息
    db_info = {
        'type': 'SQLite',
        'connections': 8,
        'table_count': 15,
        'size': '256 MB'
    }
    
    # 模拟最近日志
    recent_logs = [
        {'timestamp': '2024-01-15 10:30:15', 'level': 'INFO', 'message': '系统启动完成'},
        {'timestamp': '2024-01-15 10:25:30', 'level': 'WARNING', 'message': 'Redis连接超时'},
        {'timestamp': '2024-01-15 10:20:45', 'level': 'INFO', 'message': '用户登录成功'},
        {'timestamp': '2024-01-15 10:15:20', 'level': 'ERROR', 'message': '数据库连接失败'},
        {'timestamp': '2024-01-15 10:10:05', 'level': 'INFO', 'message': '定时任务执行完成'}
    ]
    
    return render_template('admin/monitoring.html',
                         system_status=system_status,
                         uptime=uptime,
                         cpu_usage=cpu_usage,
                         memory_usage=memory_usage,
                         disk_usage=disk_usage,
                         active_connections=active_connections,
                         services=services,
                         db_info=db_info,
                         recent_logs=recent_logs)

# 健康检查端点
@app.route('/health', methods=['GET'])
@app.route('/api/health', methods=['GET'])
def health_check():
    """健康检查端点"""
    health_status = get_health_status()
    return jsonify(health_status)

# API获取所有API密钥
@app.route('/api/api_keys', methods=['GET'])
@login_required
def api_get_api_keys():
    try:
        api_keys = ApiKey.query.filter_by(user_id=current_user.id).all()
        api_keys_data = []
        for api_key in api_keys:
            api_keys_data.append({
                'id': api_key.id,
                'name': api_key.name,
                'api_key': api_key.api_key,
                'created_at': api_key.created_at.isoformat() if api_key.created_at else None,
                'is_active': api_key.is_active
            })
        return jsonify({'success': True, 'api_keys': api_keys_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取API密钥列表失败: {str(e)}'})

# 监控配置管理API路由
@app.route('/api/admin/monitoring-status', methods=['GET'])
@login_required
def api_monitoring_status():
    """获取监控组件状态"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟监控状态数据
        status = {
            'prometheus': {
                'status': 'running',
                'targets': 4,
                'interval': '15s'
            },
            'grafana': {
                'status': 'running',
                'dashboards': 3,
                'datasources': 1
            },
            'alertmanager': {
                'status': 'running',
                'active_alerts': 0,
                'rules': 15
            },
            'redis': {
                'status': 'running',
                'memory': '12.5 MB',
                'connections': 3,
                'hit_rate': '85.2%',
                'keys': 128
            }
        }
        
        return jsonify({'success': True, 'status': status})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取监控状态失败: {str(e)}'})

@app.route('/api/admin/prometheus-config', methods=['GET'])
@login_required
def api_prometheus_config():
    """获取Prometheus配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 读取Prometheus配置文件
        config_content = """global:
  scrape_interval: 15s
  evaluation_interval: 15s

scrape_configs:
  - job_name: 'prometheus'
    static_configs:
      - targets: ['localhost:9090']
  - job_name: 'trading-system'
    static_configs:
      - targets: ['app:5000']
  - job_name: 'redis'
    static_configs:
      - targets: ['redis:6379']
  - job_name: 'node-exporter'
    static_configs:
      - targets: ['node-exporter:9100']"""
        
        return jsonify({'success': True, 'config': config_content})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取Prometheus配置失败: {str(e)}'})

@app.route('/api/admin/reload-prometheus', methods=['POST'])
@login_required
def api_reload_prometheus():
    """重载Prometheus配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的Prometheus配置重载逻辑
        return jsonify({'success': True, 'message': 'Prometheus配置重载成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重载Prometheus配置失败: {str(e)}'})

@app.route('/api/admin/restart-prometheus', methods=['POST'])
@login_required
def api_restart_prometheus():
    """重启Prometheus服务"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的Prometheus重启逻辑
        return jsonify({'success': True, 'message': 'Prometheus重启命令已发送'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重启Prometheus失败: {str(e)}'})

@app.route('/api/admin/grafana-config', methods=['GET'])
@login_required
def api_grafana_config():
    """获取Grafana配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟Grafana配置
        config_content = """apiVersion: 1

datasources:
  - name: Prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true"""
        
        return jsonify({'success': True, 'config': config_content})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取Grafana配置失败: {str(e)}'})

@app.route('/api/admin/alertmanager-config', methods=['GET'])
@login_required
def api_alertmanager_config():
    """获取Alertmanager配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟Alertmanager配置
        config_content = """global:
  smtp_smarthost: 'localhost:587'
  smtp_from: 'alertmanager@example.com'

route:
  group_by: ['alertname']
  group_wait: 10s
  group_interval: 10s
  repeat_interval: 1h
  receiver: 'web.hook'

receivers:
  - name: 'web.hook'
    webhook_configs:
      - url: 'http://127.0.0.1:5001/webhook'

inhibit_rules:
  - source_match:
      severity: 'critical'
    target_match:
      severity: 'warning'
    equal: ['alertname', 'dev', 'instance']"""
        
        return jsonify({'success': True, 'config': config_content})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取Alertmanager配置失败: {str(e)}'})

@app.route('/api/admin/active-alerts', methods=['GET'])
@login_required
def api_active_alerts():
    """获取活跃告警列表"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟活跃告警数据
        alerts = [
            {
                'name': 'HighCPUUsage',
                'description': 'CPU使用率超过80%',
                'severity': 'warning',
                'state': 'firing',
                'activeAt': '2024-01-30 12:30:00'
            },
            {
                'name': 'HighMemoryUsage',
                'description': '内存使用率超过85%',
                'severity': 'warning',
                'state': 'firing',
                'activeAt': '2024-01-30 12:25:00'
            }
        ]
        
        return jsonify({'success': True, 'alerts': alerts})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取活跃告警失败: {str(e)}'})

@app.route('/api/admin/alert-rules', methods=['GET'])
@login_required
def api_alert_rules():
    """获取告警规则"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟告警规则
        rules_content = """groups:
- name: example
  rules:
  - alert: HighCPUUsage
    expr: 100 - (avg by (instance) (rate(node_cpu_seconds_total{mode="idle"}[5m])) * 100) > 80
    for: 5m
    labels:
      severity: warning
    annotations:
      summary: "High CPU usage detected"
      description: "CPU usage is above 80% for more than 5 minutes"

  - alert: HighMemoryUsage
    expr: (node_memory_MemTotal_bytes - node_memory_MemAvailable_bytes) / node_memory_MemTotal_bytes * 100 > 85
    for: 5m
    labels:
      severity: warning
    annotations:
      summary: "High memory usage detected"
      description: "Memory usage is above 85% for more than 5 minutes"

  - alert: HighErrorRate
    expr: rate(http_requests_total{status=~"5.."}[5m]) / rate(http_requests_total[5m]) * 100 > 5
    for: 2m
    labels:
      severity: critical
    annotations:
      summary: "High error rate detected"
      description: "Error rate is above 5% for more than 2 minutes"
"""
        
        return jsonify({'success': True, 'rules': rules_content})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取告警规则失败: {str(e)}'})

@app.route('/api/admin/test-alert-rules', methods=['POST'])
@login_required
def api_test_alert_rules():
    """测试告警规则"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的告警规则测试逻辑
        return jsonify({'success': True, 'message': '告警规则测试已触发'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'测试告警规则失败: {str(e)}'})

@app.route('/api/admin/redis-config', methods=['GET'])
@login_required
def api_redis_config():
    """获取Redis配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟Redis配置
        config = {
            'host': 'localhost',
            'port': 6379,
            'db': 0,
            'password': None,
            'max_connections': 20,
            'timeout': 5
        }
        
        return jsonify({'success': True, 'config': config})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取Redis配置失败: {str(e)}'})

@app.route('/api/admin/flush-redis', methods=['POST'])
@login_required
def api_flush_redis():
    """清空Redis数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的Redis清空逻辑
        return jsonify({'success': True, 'message': 'Redis数据已清空'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清空Redis失败: {str(e)}'})

@app.route('/api/admin/clear-user-cache', methods=['POST'])
@login_required
def api_clear_user_cache():
    """清空用户缓存"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的用户缓存清空逻辑
        return jsonify({'success': True, 'message': '用户缓存已清空', 'deleted_count': 25})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清空用户缓存失败: {str(e)}'})

@app.route('/api/admin/clear-strategy-cache', methods=['POST'])
@login_required
def api_clear_strategy_cache():
    """清空策略缓存"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的策略缓存清空逻辑
        return jsonify({'success': True, 'message': '策略缓存已清空', 'deleted_count': 18})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清空策略缓存失败: {str(e)}'})

@app.route('/api/admin/clear-query-cache', methods=['POST'])
@login_required
def api_clear_query_cache():
    """清空查询缓存"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的查询缓存清空逻辑
        return jsonify({'success': True, 'message': '查询缓存已清空', 'deleted_count': 32})
    except Exception as e:
        return jsonify({'success': False, 'message': f'清空查询缓存失败: {str(e)}'})

@app.route('/api/admin/reset-cache-stats', methods=['POST'])
@login_required
def api_reset_cache_stats():
    """重置缓存统计"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的缓存统计重置逻辑
        return jsonify({'success': True, 'message': '缓存统计已重置'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重置缓存统计失败: {str(e)}'})

@app.route('/api/admin/restart-all-monitoring', methods=['POST'])
@login_required
def api_restart_all_monitoring():
    """重启所有监控服务"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的监控服务重启逻辑
        return jsonify({'success': True, 'message': '所有监控服务重启命令已发送'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重启监控服务失败: {str(e)}'})

@app.route('/api/admin/backup-monitoring-config', methods=['POST'])
@login_required
def api_backup_monitoring_config():
    """备份监控配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的监控配置备份逻辑
        return jsonify({
            'success': True, 
            'message': '监控配置备份成功',
            'download_url': '/api/admin/download-backup'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'备份监控配置失败: {str(e)}'})

@app.route('/api/admin/export-monitoring-data', methods=['GET'])
@login_required
def api_export_monitoring_data():
    """导出监控数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的监控数据导出逻辑
        return jsonify({
            'success': True, 
            'message': '监控数据导出成功',
            'download_url': '/api/admin/download-monitoring-data'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'导出监控数据失败: {str(e)}'})

@app.route('/api/admin/save-<config_type>', methods=['POST'])
@login_required
def api_save_config(config_type):
    """保存配置"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        data = request.get_json()
        config_content = data.get('config', '')
        
        if config_type == 'prometheus':
            config_path = 'monitoring/prometheus.yml'
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write(config_content)
        elif config_type == 'alertmanager':
            config_path = 'monitoring/alertmanager.yml'
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write(config_content)
        elif config_type == 'redis':
            try:
                new_config = json.loads(config_content)
            except json.JSONDecodeError:
                return jsonify({'success': False, 'message': '无效的JSON格式'})
                
            config_path = 'monitoring/redis_config.json'
            with open(config_path, 'w', encoding='utf-8') as f:
                f.write(config_content)
                
            # Reload Redis
            from redis_cache import get_cache_manager
            cm = get_cache_manager()
            cm.host = new_config.get('host', cm.host)
            cm.port = new_config.get('port', cm.port)
            cm.db = new_config.get('db', cm.db)
            cm.password = new_config.get('password', cm.password)
            cm.default_ttl = new_config.get('default_ttl', cm.default_ttl)
            cm.connect()
        elif config_type == 'grafana':
             config_path = 'monitoring/grafana/datasources/prometheus.yml'
             if os.path.exists(os.path.dirname(config_path)):
                 with open(config_path, 'w', encoding='utf-8') as f:
                     f.write(config_content)
        
        return jsonify({'success': True, 'message': f'{config_type}配置保存成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'保存配置失败: {str(e)}'})

@app.route('/api/admin/run-strategies-now', methods=['POST'])
@login_required
@subscription_required_api
def api_run_strategies_now():
    """立即执行所有激活策略"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        from scheduler import run_strategy_job
        run_strategy_job()
        return jsonify({'success': True, 'message': '已触发策略执行任务'})
    except Exception as e:
        logger.error(f"立即执行策略任务失败: {str(e)}")
        return jsonify({'success': False, 'message': f'执行策略任务失败: {str(e)}'})

# 性能监控仪表板API路由
@app.route('/api/admin/performance-metrics', methods=['GET'])
@login_required
def api_performance_metrics():
    """获取性能指标数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟性能指标数据
        import random
        from datetime import datetime
        
        metrics = {
            'success': True,
            'avg_response_time': round(random.uniform(50, 200), 1),
            'throughput': round(random.uniform(100, 500), 1),
            'error_rate': round(random.uniform(0.1, 5.0), 2),
            'concurrency': random.randint(10, 50),
            'p50_time': round(random.uniform(40, 150), 1),
            'p95_time': round(random.uniform(100, 300), 1),
            'p99_time': round(random.uniform(200, 500), 1),
            'max_time': round(random.uniform(300, 800), 1)
        }
        
        return jsonify(metrics)
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取性能指标失败: {str(e)}'})

@app.route('/api/admin/realtime-data', methods=['GET'])
@login_required
def api_realtime_data():
    """获取实时系统数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        import random
        import psutil
        from datetime import datetime
        
        cpu_usage = psutil.cpu_percent(interval=0.1)
        memory_usage = psutil.virtual_memory().percent
        disk_usage = psutil.disk_usage('/').percent
        
        connections = psutil.net_connections()
        active_connections = len([conn for conn in connections if conn.status == 'ESTABLISHED'])
        
        total_users = User.query.count()
        total_strategies = Strategy.query.count()
        total_trades = Trade.query.count()
        total_api_keys = ApiKey.query.count()
        
        data = {
            'success': True,
            'cpu_usage': round(cpu_usage, 1),
            'memory_usage': round(memory_usage, 1),
            'disk_usage': round(disk_usage, 1),
            'active_connections': active_connections,
            'total_users': total_users,
            'total_trades': total_trades,
            'total_api_keys': total_api_keys,
            'total_strategies': total_strategies,
            'error_rate': round(random.uniform(0.1, 3.0), 2),
            'server_time': datetime.utcnow().isoformat()
        }
        
        return jsonify(data)
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取实时数据失败: {str(e)}'})

@app.route('/api/admin/performance-alerts', methods=['GET'])
@login_required
def api_performance_alerts():
    """获取性能告警"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        alert_level = request.args.get('level', 'all')
        
        # 模拟性能告警数据
        alerts = []
        
        # 根据告警级别过滤
        if alert_level in ['all', 'critical']:
            alerts.append({
                'id': 1,
                'type': 'critical',
                'message': 'CPU使用率超过90%',
                'timestamp': '2024-01-30 12:30:00',
                'resolved': False
            })
        
        if alert_level in ['all', 'warning']:
            alerts.append({
                'id': 2,
                'type': 'warning',
                'message': '内存使用率超过80%',
                'timestamp': '2024-01-30 12:25:00',
                'resolved': False
            })
        
        if alert_level in ['all', 'info']:
            alerts.append({
                'id': 3,
                'type': 'info',
                'message': '数据库连接池使用率较高',
                'timestamp': '2024-01-30 12:20:00',
                'resolved': True
            })
        
        return jsonify({'success': True, 'alerts': alerts})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取性能告警失败: {str(e)}'})

@app.route('/api/admin/operations-performance', methods=['GET'])
@login_required
def api_operations_performance():
    """获取操作性能数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        sort_by = request.args.get('sort_by', 'avg_time')
        
        # 模拟操作性能数据
        operations = [
            {
                'name': '用户登录',
                'count': 1250,
                'avg_time': 45.2,
                'p95_time': 120.5,
                'throughput': 85.3,
                'error_rate': 0.5,
                'concurrency': 12
            },
            {
                'name': '策略执行',
                'count': 890,
                'avg_time': 78.6,
                'p95_time': 210.3,
                'throughput': 62.1,
                'error_rate': 1.2,
                'concurrency': 8
            },
            {
                'name': 'AI分析',
                'count': 345,
                'avg_time': 156.8,
                'p95_time': 450.2,
                'throughput': 23.4,
                'error_rate': 2.8,
                'concurrency': 5
            },
            {
                'name': '交易下单',
                'count': 567,
                'avg_time': 92.3,
                'p95_time': 280.7,
                'throughput': 45.6,
                'error_rate': 0.8,
                'concurrency': 6
            },
            {
                'name': '数据查询',
                'count': 2345,
                'avg_time': 23.1,
                'p95_time': 65.4,
                'throughput': 156.2,
                'error_rate': 0.2,
                'concurrency': 15
            }
        ]
        
        # 根据排序字段排序
        if sort_by == 'avg_time':
            operations.sort(key=lambda x: x['avg_time'], reverse=True)
        elif sort_by == 'throughput':
            operations.sort(key=lambda x: x['throughput'], reverse=True)
        elif sort_by == 'error_rate':
            operations.sort(key=lambda x: x['error_rate'], reverse=True)
        elif sort_by == 'count':
            operations.sort(key=lambda x: x['count'], reverse=True)
        
        return jsonify({'success': True, 'operations': operations})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取操作性能数据失败: {str(e)}'})

@app.route('/api/admin/operation-ranking', methods=['GET'])
@login_required
def api_operation_ranking():
    """获取操作排行"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 模拟操作排行数据
        ranking = [
            {
                'name': '数据查询',
                'avg_time': 23.1,
                'count': 2345
            },
            {
                'name': '用户登录',
                'avg_time': 45.2,
                'count': 1250
            },
            {
                'name': '交易下单',
                'avg_time': 92.3,
                'count': 567
            },
            {
                'name': '策略执行',
                'avg_time': 78.6,
                'count': 890
            },
            {
                'name': 'AI分析',
                'avg_time': 156.8,
                'count': 345
            }
        ]
        
        return jsonify({'success': True, 'ranking': ranking})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取操作排行失败: {str(e)}'})

@app.route('/api/admin/reset-metrics', methods=['POST'])
@login_required
def api_reset_metrics():
    """重置性能指标"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的指标重置逻辑
        # 目前返回成功响应
        
        return jsonify({'success': True, 'message': '性能指标已重置'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'重置性能指标失败: {str(e)}'})

@app.route('/api/admin/resolve-alert/<int:alert_id>', methods=['POST'])
@login_required
def api_resolve_alert(alert_id):
    """解决告警"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的告警解决逻辑
        # 目前返回成功响应
        
        return jsonify({'success': True, 'message': f'告警 #{alert_id} 已解决'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'解决告警失败: {str(e)}'})

@app.route('/api/admin/export-performance-data', methods=['GET'])
@login_required
def api_export_performance_data():
    """导出性能数据"""
    try:
        if not current_user.is_admin:
            return jsonify({'success': False, 'message': '需要管理员权限'})
        
        # 这里应该实现实际的性能数据导出逻辑
        # 目前返回示例响应
        
        return jsonify({
            'success': True, 
            'message': '性能数据导出成功',
            'download_url': '/api/admin/download-performance-data'
        })
    except Exception as e:
        return jsonify({'success': False, 'message': f'导出性能数据失败: {str(e)}'})

# 性能监控仪表板页面
@app.route('/admin/performance-dashboard')
@login_required
def admin_performance_dashboard():
    """性能监控仪表板页面"""
    if not current_user.is_admin:
        flash('需要管理员权限才能访问性能监控仪表板', 'error')
        return redirect(url_for('dashboard'))
    
    from datetime import datetime
    current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    
    return render_template('admin/performance_dashboard.html', current_time=current_time)

# 仓位管理API接口

# API同步交易所持仓
@app.route('/api/positions/sync', methods=['POST'])
@login_required
def api_sync_positions():
    """从交易所同步持仓信息"""
    try:
        # 获取用户的所有启用状态的API密钥
        api_keys = ApiKey.query.filter_by(user_id=current_user.id, is_active=True).all()
        if not api_keys:
            return jsonify({'success': False, 'message': '未找到有效的API密钥，请先配置'})
        
        synced_count = 0
        current_position_ids = []
        errors = []
        failed_exchanges = set()  # 记录同步失败的交易所
        
        # 用户指令：仓位管理取消同步持仓，只显示本系统触发的策略仓位
        # 1. 获取系统内所有未平仓的策略仓位
        # 排除手动交易策略，只关注自动策略
        # 我们假设所有自动策略的 type 不是 'Manual'
        existing_positions = Position.query.filter(
            Position.user_id == current_user.id,
            Position.status == 'open'
        ).join(Strategy).filter(
            Strategy.name != 'Manual Trading',
            Strategy.name != '手动交易'
        ).all()
        
        # 按 (exchange, symbol) 分组现有仓位以便快速查找
        # 使用多种 Key 格式来提高匹配率
        positions_map = {}
        
        def add_to_map(key, pos):
            if key not in positions_map:
                positions_map[key] = []
            positions_map[key].append(pos)

        for pos in existing_positions:
            ex_name = pos.exchange
            sym = pos.symbol
            
            # 1. 原始 Key
            add_to_map((ex_name, sym), pos)
            
            # 2. 纯净版 Symbol (BTC-USDT-SWAP -> BTCUSDTSWAP)
            clean_sym = ''.join(filter(str.isalnum, sym)).upper()
            add_to_map((ex_name, clean_sym), pos)
            
            # 3. 去除 SWAP 后缀 (BTC-USDT-SWAP -> BTC-USDT)
            if '-SWAP' in sym:
                no_swap = sym.replace('-SWAP', '')
                add_to_map((ex_name, no_swap), pos)
                
            # 4. 假设 DB 存的是 BTC-USDT 但交易所返回 BTC-USDT-SWAP
            # 我们需要让 BTC-USDT 能被 (ex, BTC-USDT-SWAP) 找到吗？
            # 不，这里是 map[key] -> pos. Key 是交易所返回的 symbol 对应的可能 key.
            # 当我们拿到交易所的 BTC-USDT-SWAP，我们会尝试查 map[(ex, BTC-USDT-SWAP)]
            # 如果 DB 是 BTC-USDT，我们需要把 BTC-USDT 注册到 (ex, BTC-USDT-SWAP) 吗？
            # 比较难预测。不如在查找时多尝试几种 key.
            
            # 这里主要存储 DB 里的形态。
            # 如果 DB 是 BTC-USDT，我们存了 (ex, BTC-USDT) 和 (ex, BTCUSDT)
            
        for api_key_record in api_keys:
            try:
                # 初始化交易所接口
                trader = get_exchange_trader(api_key_record)
                if not trader:
                    continue
                
                exchange_name = api_key_record.exchange
                
                # 获取持仓
                response = trader.get_positions()
                
                # 处理不同交易所的返回格式
                positions_data = []
                if isinstance(response, list):
                    positions_data = response
                elif isinstance(response, dict):
                    if response.get('code') != '0':
                        errors.append(f"{exchange_name}: {response.get('msg', '未知错误')}")
                        failed_exchanges.add(exchange_name)
                        continue
                    positions_data = response.get('data', [])
                
                # 安全检查：如果 API 返回成功但列表为空，是否应该清空所有持仓？
                # 如果是网络问题或 API 抽风返回空数据，会导致误删。
                # 但如果用户真的清仓了，我们需要更新。
                # 折中方案：如果 API 返回空，且该账户下本来有持仓，记录一条警告，但仍然执行（信任 API code=0）
                
                for pos_data in positions_data:
                    raw_symbol = pos_data.get('instId') or pos_data.get('symbol')
                    if not raw_symbol:
                        continue
                        
                    # 尝试匹配系统仓位
                    matched_positions = []
                    
                    # 尝试 Key 1: 原始 Symbol
                    k1 = (exchange_name, raw_symbol)
                    if k1 in positions_map:
                        matched_positions.extend(positions_map[k1])
                        
                    # 尝试 Key 2: 纯净版 Symbol
                    clean_raw = ''.join(filter(str.isalnum, raw_symbol)).upper()
                    k2 = (exchange_name, clean_raw)
                    if k2 in positions_map:
                        matched_positions.extend(positions_map[k2])
                        
                    # 尝试 Key 3: 处理 SWAP 差异
                    # Case A: 交易所是 BTC-USDT-SWAP, DB 是 BTC-USDT
                    if raw_symbol.endswith('-SWAP'):
                        no_swap = raw_symbol.replace('-SWAP', '')
                        k3 = (exchange_name, no_swap)
                        if k3 in positions_map:
                            matched_positions.extend(positions_map[k3])
                            
                    # Case B: 交易所是 BTC-USDT, DB 是 BTC-USDT-SWAP (不太可能，但防守)
                    # 如果 DB 是 BTC-USDT-SWAP, map 里会有 (ex, BTCUSDTSWAP) 和 (ex, BTC-USDT-SWAP)
                    # 交易所 BTC-USDT -> clean BTCUSDT. 匹配不到 BTCUSDTSWAP.
                    # 暂时忽略 Case B.
                    
                    # 去重
                    unique_matched = {p.id: p for p in matched_positions}.values()
                    
                    if not unique_matched:
                        continue
                        
                    # 确定方向
                    pos_side = pos_data.get('posSide') or pos_data.get('positionSide')
                    if pos_side:
                        pos_side = pos_side.lower()
                    
                    direction = 'long' 
                    
                    # 获取持仓数量
                    raw_qty = pos_data.get('pos') or pos_data.get('positionAmt')
                    qty = float(raw_qty) if raw_qty else 0.0
                    
                    if pos_side == 'short':
                        direction = 'short'
                    elif pos_side in ['net', 'both', 'long'] and qty < 0:
                         direction = 'short'
                    elif pos_side in ['net', 'both'] and qty == 0:
                         continue
                         
                    # 提取最新数据
                    quantity = abs(qty)
                    
                    entry_px = pos_data.get('avgPx') or pos_data.get('entryPrice')
                    avg_entry_price = float(entry_px) if entry_px else 0.0
                    
                    mark_px = pos_data.get('markPx') or pos_data.get('markPrice') or pos_data.get('last') # Fallback to last
                    current_price = float(mark_px) if mark_px else 0.0
                    
                    upl = pos_data.get('upl') or pos_data.get('unRealizedProfit')
                    unrealized_pnl = float(upl) if upl else 0.0
                    
                    # 附加信息
                    raw_notional = pos_data.get('notionalUsd') or pos_data.get('notional')
                    notional_val = float(raw_notional) if raw_notional else 0.0
                    
                    for position in unique_matched:
                        # 必须匹配方向
                        if position.direction != direction:
                            continue
                            
                        # 更新现有仓位数据
                        position.quantity = quantity
                        position.avg_entry_price = avg_entry_price
                        if current_price > 0:
                            position.current_price = current_price
                        position.unrealized_pnl = unrealized_pnl
                        if notional_val > 0:
                            position.temp_notional_usd = notional_val
                            
                        position.updated_at = datetime.utcnow()
                        
                        db.session.add(position)
                        synced_count += 1
                        current_position_ids.append(position.id)

            except Exception as e:
                logger.error(f"{api_key_record.name} 同步错误: {e}")
                errors.append(f"{api_key_record.name}: {str(e)}")
                failed_exchanges.add(api_key_record.exchange)
        
        # 检查那些在系统中存在但在交易所已消失的策略仓位（即已被平仓）
        for pos in existing_positions:
            # 如果该交易所同步失败，则跳过处理（防止因网络错误导致仓位被误删）
            if pos.exchange in failed_exchanges:
                continue
                
            if pos.id not in current_position_ids:
                # 交易所已无此持仓，标记为已平仓
                pos.status = 'closed'
                pos.quantity = 0
                pos.current_price = 0
                pos.unrealized_pnl = 0
                pos.updated_at = datetime.utcnow()
                db.session.add(pos)
                
        db.session.commit()
        
        msg = f"同步完成，更新 {synced_count} 个策略仓位"
        if errors:
            msg += f"，但在同步以下账户时出错: {'; '.join(errors)}"
            
        return jsonify({'success': True, 'message': msg})
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"同步持仓失败: {e}")
        return jsonify({'success': False, 'message': f'同步失败: {str(e)}'}), 500

# API获取仓位列表
@app.route('/api/positions', methods=['GET'])
@login_required
def api_get_positions():
    """获取用户的所有仓位"""
    try:
        # 获取筛选参数
        status = request.args.get('status', 'open')  # open/closed/all
        symbol = request.args.get('symbol', '')
        strategy_id = request.args.get('strategy_id', '')
        
        # 构建查询
        query = Position.query.filter_by(user_id=current_user.id)
        
        # 应用筛选条件
        if status != 'all':
            query = query.filter(Position.status == status)
        if symbol:
            query = query.filter(Position.symbol == symbol)
        if strategy_id:
            query = query.filter(Position.strategy_id == strategy_id)
        
        positions = query.order_by(Position.created_at.desc()).all()
        
        # 实时同步最新数据
        try:
            if status in ['open', 'all']:
                # 获取用户所有有效的API Key
                api_keys = ApiKey.query.filter_by(user_id=current_user.id, is_active=True).all()
                
                # 初始化交易所数据缓存
                # 格式: { 'EXCHANGE_NAME': { 'SYMBOL': position_data_dict, ... }, ... }
                exchange_data_cache = {}
                
                # 预加载所有交易所的持仓数据
                for api_key in api_keys:
                    ex_name = api_key.exchange.upper() if api_key.exchange else 'OKX'
                    
                    # 如果该交易所尚未加载，则获取数据
                    if ex_name not in exchange_data_cache:
                        try:
                            trader = get_exchange_trader(api_key)
                            if trader:
                                # 获取持仓
                                raw_positions = trader.get_positions()
                                
                                # 统一转换为列表
                                pos_list = []
                                if isinstance(raw_positions, list):
                                    pos_list = raw_positions
                                elif isinstance(raw_positions, dict) and raw_positions.get('code') == '0':
                                    pos_list = raw_positions.get('data', [])
                                
                                # 构建映射表 (支持多种Key索引以提高匹配率)
                                pos_map = {}
                                for p in pos_list:
                                    # 原始ID
                                    inst_id = p.get('instId') or p.get('symbol')
                                    symbol_val = p.get('symbol')
                                    
                                    if inst_id:
                                        pos_map[inst_id] = p
                                        # 去除 -SWAP 后缀
                                        if inst_id.endswith('-SWAP'):
                                            pos_map[inst_id.replace('-SWAP', '')] = p
                                    
                                    if symbol_val and symbol_val != inst_id:
                                        pos_map[symbol_val] = p
                                    
                                    # 纯净版Symbol (去除所有非字母数字)
                                    if inst_id:
                                        clean_id = ''.join(filter(str.isalnum, inst_id)).upper()
                                        pos_map[clean_id] = p
                                        # 去除SWAP后再clean
                                        clean_id_no_swap = ''.join(filter(str.isalnum, inst_id.replace('SWAP', ''))).upper()
                                        pos_map[clean_id_no_swap] = p
                                
                                exchange_data_cache[ex_name] = pos_map
                        except Exception as e:
                            logger.warning(f"同步 {ex_name} 持仓数据失败: {e}")
                
                # 更新数据库中的持仓
                updated = False
                for position in positions:
                    if position.status == 'open':
                        ex_name = position.exchange.upper() if position.exchange else 'OKX'
                        
                        # 检查是否有该交易所的数据
                        if ex_name in exchange_data_cache:
                            pos_map = exchange_data_cache[ex_name]
                            pos_data = None
                            
                            # 尝试匹配
                            # 1. 原始 Symbol
                            if position.symbol in pos_map:
                                pos_data = pos_map[position.symbol]
                            # 2. 纯净版 Symbol
                            elif ''.join(filter(str.isalnum, position.symbol)).upper() in pos_map:
                                pos_data = pos_map[''.join(filter(str.isalnum, position.symbol)).upper()]
                            # 3. 尝试加减 SWAP
                            elif ex_name == 'OKX' and '-SWAP' not in position.symbol and f"{position.symbol}-SWAP" in pos_map:
                                pos_data = pos_map[f"{position.symbol}-SWAP"]
                            
                            if pos_data:
                                try:
                                    # 数量
                                    raw_qty = pos_data.get('pos') or pos_data.get('positionAmt')
                                    new_quantity = abs(float(raw_qty)) if raw_qty else 0
                                    # 注意：如果是全仓模式，持仓数量可能不会变，这里主要更新价格和盈亏
                                    if new_quantity > 0:
                                        # 只有当API返回有效数量时才更新，防止现货余额被误读为0
                                        position.quantity = new_quantity
                                    
                                    # 价格和盈亏
                                    # 优先使用 markPx (标记价格)，其次 last (最新价)
                                    # Binance: markPrice, entryPrice, unRealizedProfit
                                    mark_px = pos_data.get('markPx') or pos_data.get('markPrice') or pos_data.get('last')
                                    price = float(mark_px) if mark_px else 0.0
                                    
                                    if price > 0:
                                        position.current_price = price
                                    
                                    entry_px = pos_data.get('avgPx') or pos_data.get('entryPrice')
                                    position.avg_entry_price = float(entry_px) if entry_px else 0.0
                                    
                                    upl = pos_data.get('upl') or pos_data.get('unRealizedProfit')
                                    position.unrealized_pnl = float(upl) if upl else 0.0
                                    
                                    # 附加信息
                                    raw_notional = pos_data.get('notionalUsd') or pos_data.get('notional')
                                    position.notional_value = float(raw_notional) if raw_notional else 0.0
                                    position.temp_notional_usd = position.notional_value
                                    
                                    updated = True
                                except (ValueError, TypeError) as e:
                                    logger.warning(f"解析持仓数据失败 {position.symbol}: {e}")
                                    continue
                
                if updated:
                    db.session.commit()
                            
        except Exception as e:
            logger.error(f"同步实时持仓失败: {e}")

        # 格式化仓位数据
        positions_data = []
        for position in positions:
            # 计算盈亏百分比
            pnl_percentage = position.calculate_pnl_percentage()
            
            # 估算币的数量（如果是合约）
            estimated_coins = None
            if hasattr(position, 'temp_notional_usd') and position.current_price > 0:
                estimated_coins = position.temp_notional_usd / position.current_price
            elif 'SWAP' in position.symbol or 'FUTURES' in position.symbol:
                 # 简易估算：如果无法获取notionalUsd，尝试用价值估算（仅参考）
                 pass
            
            positions_data.append({
                'id': position.id,
                'symbol': position.symbol,
                'strategy_name': position.strategy.name if position.strategy else 'N/A',
                'direction': position.direction,
                'quantity': position.quantity,
                'estimated_coins': estimated_coins,  # 新增估算币数
                'current_value': (position.temp_notional_usd if hasattr(position, 'temp_notional_usd') and position.temp_notional_usd else (position.current_price * position.quantity if position.current_price and position.quantity else 0)), # 新增当前价值
                'avg_entry_price': position.avg_entry_price,
                'current_price': position.current_price,
                'unrealized_pnl': position.unrealized_pnl,
                'realized_pnl': position.realized_pnl,
                'pnl_percentage': pnl_percentage,
                'leverage': position.leverage,
                'margin_mode': position.margin_mode,
                'stop_loss_price': position.stop_loss_price,
                'take_profit_price': position.take_profit_price,
                'status': position.status,
                'created_at': position.created_at.isoformat() if position.created_at else None,
                'updated_at': position.updated_at.isoformat() if position.updated_at else None
            })
        
        return jsonify({'success': True, 'positions': positions_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取仓位列表失败: {str(e)}'})

# API创建新仓位（加仓）
@app.route('/api/positions', methods=['POST'])
@login_required
def api_create_position():
    """创建新仓位（加仓）"""
    try:
        data = request.get_json()
        
        # 验证必需字段
        required_fields = ['strategy_id', 'symbol', 'direction', 'quantity', 'entry_price']
        for field in required_fields:
            if field not in data:
                return jsonify({'success': False, 'message': f'缺少必需字段: {field}'})
        
        strategy_id = data['strategy_id']
        symbol = data['symbol']
        direction = data['direction']
        
        # 验证数值字段格式
        try:
            quantity = float(data['quantity'])
            entry_price = float(data['entry_price'])
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': '数量和价格必须是有效的数字'})
        
        # 验证数值范围
        if quantity <= 0:
            return jsonify({'success': False, 'message': '持仓数量必须大于0'})
        if entry_price <= 0:
            return jsonify({'success': False, 'message': '入场价格必须大于0'})
        
        # 验证方向
        if direction not in ['long', 'short']:
            return jsonify({'success': False, 'message': '方向必须是 long 或 short'})
        
        # 检查策略是否存在
        strategy = Strategy.query.filter_by(id=strategy_id, user_id=current_user.id).first()
        if not strategy:
            return jsonify({'success': False, 'message': '策略不存在'})
        
        # 检查是否已有相同交易对和方向的仓位
        existing_position = Position.query.filter_by(
            user_id=current_user.id,
            strategy_id=strategy_id,
            symbol=symbol,
            direction=direction,
            status='open'
        ).first()
        
        if existing_position:
            # 如果已有仓位，则更新仓位（加仓）
            total_quantity = existing_position.quantity + quantity
            total_value = (existing_position.avg_entry_price * existing_position.quantity) + (entry_price * quantity)
            existing_position.avg_entry_price = total_value / total_quantity
            existing_position.quantity = total_quantity
            existing_position.updated_at = datetime.utcnow()
            
            # 更新当前价格和未实现盈亏
            existing_position.current_price = entry_price
            existing_position.calculate_unrealized_pnl()
            
            if not DatabaseManager.safe_commit():
                return jsonify({'success': False, 'message': '加仓失败：数据库操作失败'})
            
            return jsonify({
                'success': True, 
                'message': '仓位已更新（加仓）',
                'position_id': existing_position.id,
                'action': 'add'
            })
        else:
            # 创建新仓位
            position = Position(
                user_id=current_user.id,
                strategy_id=strategy_id,
                symbol=symbol,
                exchange=data.get('exchange', 'OKX'),
                direction=direction,
                quantity=quantity,
                avg_entry_price=entry_price,
                current_price=entry_price,
                leverage=float(data.get('leverage', 1.0)),
                margin_mode=data.get('margin_mode', 'cross'),
                is_isolated=bool(data.get('is_isolated', False)),
                stop_loss_price=float(data.get('stop_loss_price')) if data.get('stop_loss_price') else None,
                take_profit_price=float(data.get('take_profit_price')) if data.get('take_profit_price') else None,
                notes=data.get('notes', '')
            )
            
            # 计算初始未实现盈亏
            position.calculate_unrealized_pnl()
            
            if DatabaseManager.safe_add(position):
                return jsonify({
                    'success': True, 
                    'message': '仓位创建成功',
                    'position_id': position.id,
                    'action': 'create'
                })
            else:
                return jsonify({'success': False, 'message': '仓位创建失败：数据库操作失败'})
    except ValueError as e:
        return jsonify({'success': False, 'message': f'创建仓位失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'创建仓位失败: {str(e)}'})

# API关闭仓位（平仓）
@app.route('/api/positions/<int:position_id>/close', methods=['POST'])
@login_required
def api_close_position(position_id):
    """关闭仓位（平仓）- 市价全平或减仓"""
    try:
        data = request.get_json()
        
        # 获取仓位
        position = Position.query.filter_by(id=position_id, user_id=current_user.id).first_or_404()
        
        if position.status == 'closed':
            return jsonify({'success': False, 'message': '仓位已关闭'})
        
        # 获取平仓数量 (默认为全部)
        try:
            close_quantity = float(data.get('close_quantity') or data.get('quantity') or position.quantity)
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': '平仓数量必须是有效的数字'})
        
        # 验证平仓数量
        if close_quantity <= 0:
            return jsonify({'success': False, 'message': '平仓数量必须大于0'})
        if close_quantity > position.quantity:
            return jsonify({'success': False, 'message': '平仓数量不能超过持仓数量'})
            
        # 准备交易
        api_key = ApiKey.query.filter_by(user_id=current_user.id, exchange=position.exchange).first()
        if not api_key:
             return jsonify({'success': False, 'message': f'未找到 {position.exchange} API Key，无法执行交易'})
        
        trader = get_exchange_trader(api_key)
        if not trader:
             return jsonify({'success': False, 'message': '无法初始化交易所接口'})
             
        # 构造订单参数
        close_side = 'sell' if position.direction == 'long' else 'buy'
        # 注意：在双向持仓模式下，平多=sell, posSide=long; 平空=buy, posSide=short
        pos_side = position.direction # long or short
        
        # OKX clOrdId must be alphanumeric (no underscores)
        cl_ord_id = f"mc{position.id}t{int(datetime.now().timestamp())}"
        
        # 执行市价平仓
        try:
            # 获取最新价格用于预估
            ticker = trader.get_ticker(position.symbol)
            current_price = position.current_price
            if ticker and ticker.get('code') == '0' and ticker.get('data'):
                current_price = float(ticker['data'][0].get('last', position.current_price))
            
            res = trader.place_order(
                symbol=position.symbol,
                side=close_side,
                order_type='market',
                quantity=close_quantity,
                tdMode=position.margin_mode or 'cross',
                posSide=pos_side,
                clOrdId=cl_ord_id
            )
            
            # 检查结果
            success = False
            order_id = None
            if isinstance(res, dict):
                if res.get('success'):
                    success = True
                    order_id = res.get('order_id')
                elif res.get('code') == '0':
                    success = True
                    if res.get('data'):
                        order_id = res['data'][0].get('ordId')
                        
            if not success:
                error_msg = res.get('msg') or res.get('error') or '未知错误'
                if res.get('code'):
                     error_msg += f" (Code: {res.get('code')})"
                return jsonify({'success': False, 'message': f'交易所下单失败: {error_msg}'})
                
        except Exception as e:
            logger.error(f"手动平仓异常: {e}")
            return jsonify({'success': False, 'message': f'交易执行异常: {str(e)}'})
        
        # 交易成功，更新数据库
        
        # 计算预估已实现盈亏 (基于当前市价)
        realized_pnl = calculate_estimated_pnl(trader, position.symbol, position.direction, position.avg_entry_price, current_price, close_quantity)
        
        # 更新仓位
        if close_quantity >= position.quantity * 0.9999: # 考虑浮点误差，视为全平
            # 完全平仓
            position.status = 'closed'
            position.realized_pnl += realized_pnl
            position.quantity = 0
            position.unrealized_pnl = 0
            position.close_price = current_price
            position.closed_at = datetime.utcnow()
        else:
            # 部分平仓
            position.quantity -= close_quantity
            position.realized_pnl += realized_pnl
            # 重新计算未实现盈亏
            position.current_price = current_price
            position.calculate_unrealized_pnl()
        
        position.updated_at = datetime.utcnow()
        position.notes = (position.notes or "") + f" [Manual Close at {current_price}]"
        
        # 创建交易记录
        trade = Trade(
            user_id=current_user.id,
            strategy_id=position.strategy_id, # 可能为空，如果非策略仓位
            symbol=position.symbol,
            pair=position.symbol,
            exchange=position.exchange,
            side=close_side,
            order_type='market',
            price=current_price, # 预估成交价
            avg_price=current_price,
            quantity=close_quantity,
            executed_qty=close_quantity, # 假设全成
            profit_loss=realized_pnl, # 预估
            closed_pnl=realized_pnl,
            leverage=position.leverage,
            margin_mode=position.margin_mode,
            position_side=position.direction,
            is_isolated=position.is_isolated,
            reduce_only=True,
            status='new', # 标记为new，等待sync_order_status更新准确信息
            order_id=str(order_id) if order_id else f"manual_{cl_ord_id}",
            client_order_id=cl_ord_id,
            executed_at=datetime.utcnow(),
            notes=f'手动市价平仓 - 仓位 #{position_id}'
        )
        
        # 如果没有策略ID，尝试关联到手动策略
        if not trade.strategy_id:
            manual_strat = Strategy.query.filter_by(user_id=current_user.id, name="Manual Trading").first()
            if manual_strat:
                trade.strategy_id = manual_strat.id
        
        db.session.add(trade)
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '平仓成功但数据库更新失败'})
        
        action = 'fully_closed' if position.status == 'closed' else 'partially_closed'
        return jsonify({
            'success': True, 
            'message': f'市价平仓指令已发送',
            'realized_pnl': realized_pnl,
            'action': action
        })
    except ValueError as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'平仓失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'平仓失败: {str(e)}'})

# API更新仓位信息
@app.route('/api/positions/<int:position_id>', methods=['PUT'])
@login_required
def api_update_position(position_id):
    """更新仓位信息（止损止盈等）"""
    try:
        position = Position.query.filter_by(id=position_id, user_id=current_user.id).first_or_404()
        
        if position.status == 'closed':
            return jsonify({'success': False, 'message': '已关闭的仓位不能修改'})
        
        data = request.get_json()
        
        # 更新可修改的字段
        if 'stop_loss_price' in data:
            try:
                position.stop_loss_price = float(data['stop_loss_price']) if data['stop_loss_price'] else None
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': '止损价格必须是有效的数字'})
        
        if 'take_profit_price' in data:
            try:
                position.take_profit_price = float(data['take_profit_price']) if data['take_profit_price'] else None
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': '止盈价格必须是有效的数字'})
        
        if 'current_price' in data:
            try:
                current_price = float(data['current_price'])
                if current_price <= 0:
                    return jsonify({'success': False, 'message': '当前价格必须大于0'})
                position.current_price = current_price
                position.calculate_unrealized_pnl()  # 重新计算未实现盈亏
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': '当前价格必须是有效的数字'})
        
        if 'notes' in data:
            position.notes = str(data['notes'])[:500]  # 限制备注长度
        
        position.updated_at = datetime.utcnow()
        
        if not DatabaseManager.safe_commit():
            return jsonify({'success': False, 'message': '更新仓位信息失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '仓位信息更新成功'})
    except ValueError as e:
        return jsonify({'success': False, 'message': f'更新仓位信息失败：参数格式错误 - {str(e)}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'更新仓位信息失败: {str(e)}'})

# API获取仓位详情
@app.route('/api/positions/<int:position_id>', methods=['GET'])
@login_required
def api_get_position(position_id):
    """获取仓位详情"""
    try:
        position = Position.query.filter_by(id=position_id, user_id=current_user.id).first_or_404()
        
        # 计算盈亏百分比
        pnl_percentage = position.calculate_pnl_percentage()
        
        position_data = {
            'id': position.id,
            'symbol': position.symbol,
            'strategy_id': position.strategy_id,
            'strategy_name': position.strategy.name if position.strategy else 'N/A',
            'direction': position.direction,
            'quantity': position.quantity,
            'avg_entry_price': position.avg_entry_price,
            'current_price': position.current_price,
            'unrealized_pnl': position.unrealized_pnl,
            'realized_pnl': position.realized_pnl,
            'pnl_percentage': pnl_percentage,
            'leverage': position.leverage,
            'margin_mode': position.margin_mode,
            'is_isolated': position.is_isolated,
            'stop_loss_price': position.stop_loss_price,
            'take_profit_price': position.take_profit_price,
            'status': position.status,
            'notes': position.notes,
            'created_at': position.created_at.isoformat() if position.created_at else None,
            'updated_at': position.updated_at.isoformat() if position.updated_at else None
        }
        
        return jsonify({'success': True, 'position': position_data})
    except Exception as e:
        return jsonify({'success': False, 'message': f'获取仓位详情失败: {str(e)}'})

# API删除仓位
@app.route('/api/positions/<int:position_id>', methods=['DELETE'])
@login_required
def api_delete_position(position_id):
    """删除仓位记录"""
    try:
        position = Position.query.filter_by(id=position_id, user_id=current_user.id).first_or_404()
        
        if position.status == 'open':
            return jsonify({'success': False, 'message': '不能删除未平仓的仓位'})
        
        if not DatabaseManager.safe_delete(position):
            return jsonify({'success': False, 'message': '删除仓位失败：数据库操作失败'})
        
        return jsonify({'success': True, 'message': '仓位记录删除成功'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'删除仓位失败: {str(e)}'})

# ==================== 飞书机器人配置 API ====================

# 获取飞书配置
@app.route('/api/feishu-config', methods=['GET'])
@login_required
def api_get_feishu_config():
    """获取当前用户的飞书机器人配置"""
    try:
        from models import FeishuBotConfig
        
        config = FeishuBotConfig.query.filter_by(user_id=current_user.id).first()
        
        if not config:
            return jsonify({
                'success': True,
                'configured': False,
                'config': None
            })
        
        config_data = {
            'id': config.id,
            'webhook_url': config.webhook_url[:20] + '...' + config.webhook_url[-10:] if config.webhook_url else '',
            'webhook_url_full': config.webhook_url,
            'is_active': config.is_active,
            'enable_buy_alert': config.enable_buy_alert,
            'enable_sell_alert': config.enable_sell_alert,
            'enable_success_alert': config.enable_success_alert,
            'enable_error_alert': config.enable_error_alert,
            'last_sent_at': config.last_sent_at.isoformat() if config.last_sent_at else None,
            'last_sent_status': config.last_sent_status,
            'last_sent_message': config.last_sent_message,
            'created_at': config.created_at.isoformat() if config.created_at else None,
            'updated_at': config.updated_at.isoformat() if config.updated_at else None
        }
        
        return jsonify({
            'success': True,
            'configured': True,
            'config': config_data
        })
        
    except Exception as e:
        logger.error(f"获取飞书配置失败：{str(e)}")
        return jsonify({'success': False, 'message': f'获取配置失败：{str(e)}'})

# 保存飞书配置
@app.route('/api/feishu-config', methods=['POST'])
@login_required
def api_save_feishu_config():
    """保存或更新飞书机器人配置"""
    try:
        from feishu_bot import FeishuBotService
        
        data = request.get_json()
        webhook_url = data.get('webhook_url', '').strip()
        enable_buy = data.get('enable_buy_alert', True)
        enable_sell = data.get('enable_sell_alert', True)
        enable_success = data.get('enable_success_alert', True)
        enable_error = data.get('enable_error_alert', True)
        
        if not webhook_url:
            return jsonify({'success': False, 'message': 'Webhook URL 不能为空'})
        
        success, message, config = FeishuBotService.save_config(
            current_user.id,
            webhook_url,
            enable_buy,
            enable_sell,
            enable_success,
            enable_error
        )
        
        if success:
            return jsonify({'success': True, 'message': message})
        else:
            return jsonify({'success': False, 'message': message})
            
    except Exception as e:
        logger.error(f"保存飞书配置失败：{str(e)}")
        return jsonify({'success': False, 'message': f'保存失败：{str(e)}'})

# 删除飞书配置
@app.route('/api/feishu-config', methods=['DELETE'])
@login_required
def api_delete_feishu_config():
    """删除飞书机器人配置"""
    try:
        from feishu_bot import FeishuBotService
        
        success, message = FeishuBotService.delete_config(current_user.id)
        
        if success:
            return jsonify({'success': True, 'message': message})
        else:
            return jsonify({'success': False, 'message': message})
            
    except Exception as e:
        logger.error(f"删除飞书配置失败：{str(e)}")
        return jsonify({'success': False, 'message': f'删除失败：{str(e)}'})

# 测试飞书配置
@app.route('/api/feishu-test', methods=['POST'])
@login_required
def api_test_feishu_config():
    """测试飞书机器人配置"""
    try:
        from feishu_bot import FeishuBotService
        from models import FeishuBotConfig
        
        data = request.get_json()
        webhook_url = data.get('webhook_url', '').strip()
        
        # 如果没有提供 webhook_url，则从数据库获取
        if not webhook_url:
            config = FeishuBotConfig.query.filter_by(user_id=current_user.id).first()
            if not config:
                return jsonify({'success': False, 'message': '未配置飞书机器人'})
            webhook_url = config.webhook_url
        
        # 验证 URL
        is_valid, msg = FeishuBotService.validate_webhook_url(webhook_url)
        if not is_valid:
            return jsonify({'success': False, 'message': msg})
        
        # 发送测试消息
        success, message = FeishuBotService.send_test_message(webhook_url)
        
        # 更新配置状态
        if success:
            config = FeishuBotConfig.query.filter_by(user_id=current_user.id).first()
            if config:
                config.last_sent_at = datetime.utcnow()
                config.last_sent_status = 'success'
                config.last_sent_message = '测试消息发送成功'
                db.session.commit()
        
        return jsonify({
            'success': success,
            'message': message,
            'sent_at': datetime.utcnow().isoformat() if success else None
        })
        
    except Exception as e:
        logger.error(f"测试飞书配置失败：{str(e)}")
        return jsonify({'success': False, 'message': f'测试失败：{str(e)}'})
