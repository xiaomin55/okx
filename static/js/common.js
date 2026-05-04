/**
 * OKX自动交易系统 - 公共JavaScript工具库
 * 提供通用的前端功能，减少代码重复
 */

// 通用工具类
class CommonUtils {
    
    /**
     * 显示Toast消息
     * @param {string} message - 消息内容
     * @param {string} type - 消息类型: 'info', 'success', 'warning', 'error'
     * @param {number} duration - 显示时长(毫秒)，默认3000
     */
    static showToast(message, type = 'info', duration = 3000) {
        // 移除已存在的toast
        const existingToast = document.querySelector('.common-toast');
        if (existingToast) {
            existingToast.remove();
        }
        
        // 创建新的toast
        const toast = document.createElement('div');
        toast.className = `alert alert-${type} shadow-lg fixed top-4 right-4 z-50 max-w-md common-toast`;
        toast.innerHTML = `<div><span>${message}</span></div>`;
        document.body.appendChild(toast);
        
        // 自动移除
        setTimeout(() => {
            if (toast.parentNode) {
                toast.remove();
            }
        }, duration);
        
        return toast;
    }

    /**
     * 显示确认对话框
     * @param {string} title - 对话框标题
     * @param {string} message - 对话框消息
     * @param {string} confirmText - 确认按钮文本
     * @param {string} cancelText - 取消按钮文本
     * @returns {Promise<boolean>} 用户是否确认
     */
    static showConfirmDialog(title, message, confirmText = '确定', cancelText = '取消') {
        return new Promise(function(resolve) {
            // 创建确认对话框元素
            const dialog = document.createElement('div');
            dialog.className = 'fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 common-confirm-dialog';
            dialog.innerHTML = `
                <div class="bg-white rounded-lg shadow-xl p-6 max-w-md w-full mx-4">
                    <div class="flex items-center justify-between mb-4">
                        <h3 class="text-lg font-semibold text-gray-900">${title}</h3>
                        <button class="close-dialog text-gray-400 hover:text-gray-500">
                            <i class="fas fa-times"></i>
                        </button>
                    </div>
                    <div class="mb-6">
                        <p class="text-gray-700">${message}</p>
                    </div>
                    <div class="flex justify-end space-x-3">
                        <button class="cancel-btn btn btn-outline">
                            ${cancelText}
                        </button>
                        <button class="confirm-btn btn btn-primary">
                            ${confirmText}
                        </button>
                    </div>
                </div>
            `;
            
            // 添加到页面
            document.body.appendChild(dialog);
            
            // 获取按钮元素
            const closeDialog = dialog.querySelector('.close-dialog');
            const cancelBtn = dialog.querySelector('.cancel-btn');
            const confirmBtn = dialog.querySelector('.confirm-btn');
            
            // 关闭对话框函数
            function closeDialogFunc() {
                dialog.remove();
                resolve(false);
            }
            
            // 确认函数
            function confirmFunc() {
                dialog.remove();
                resolve(true);
            }
            
            // 绑定事件
            closeDialog.addEventListener('click', closeDialogFunc);
            cancelBtn.addEventListener('click', closeDialogFunc);
            confirmBtn.addEventListener('click', confirmFunc);
            
            // ESC键关闭对话框
            function keyHandler(e) {
                if (e.key === 'Escape') {
                    closeDialogFunc();
                    document.removeEventListener('keydown', keyHandler);
                }
            }
            
            document.addEventListener('keydown', keyHandler);
        });
    }

    static setButtonLoading(button, isLoading, loadingText = '加载中...') {
        if (isLoading) {
            if (!button.hasAttribute('data-original-text')) {
                button.setAttribute('data-original-text', button.innerHTML);
            }
            button.disabled = true;
            button.innerHTML = `<i class="fas fa-spinner fa-spin mr-2"></i>${loadingText}`;
        } else {
            button.disabled = false;
            const originalText = button.getAttribute('data-original-text');
            if (originalText) {
                button.innerHTML = originalText;
                button.removeAttribute('data-original-text');
            }
        }
    }

    static showLoadingState(button, loadingText = '加载中...') {
        this.setButtonLoading(button, true, loadingText);
    }

    static hideLoadingState(button) {
        this.setButtonLoading(button, false);
    }

    /**
     * 带错误处理的fetch请求
     * @param {string} url - 请求URL
     * @param {Object} options - fetch选项
     * @returns {Promise<any>} 响应数据
     */
    static async fetchWithErrorHandling(url, options = {}) {
        try {
            const response = await fetch(url, options);
            
            if (!response.ok) {
                throw new Error(`HTTP错误! 状态码: ${response.status}`);
            }
            
            const data = await response.json();
            return data;
        } catch (error) {
            console.error('Fetch请求错误:', error);
            
            // 根据错误类型显示不同的提示
            let errorMessage = '网络请求失败';
            if (error.name === 'TypeError') {
                errorMessage = '网络连接失败，请检查网络设置';
            } else if (error.message.includes('HTTP错误')) {
                errorMessage = `服务器错误: ${error.message}`;
            }
            
            this.showToast(errorMessage, 'error');
            throw error;
        }
    }

    /**
     * 简单的数据缓存
     * @param {string} key - 缓存键
     * @param {any} data - 缓存数据
     * @param {number} ttl - 缓存时间(毫秒)，默认5分钟
     */
    static setCache(key, data, ttl = 300000) {
        try {
            const item = {
                data: data,
                expiry: Date.now() + ttl
            };
            localStorage.setItem(`okx_cache_${key}`, JSON.stringify(item));
        } catch (error) {
            console.warn('缓存设置失败:', error);
        }
    }

    /**
     * 获取缓存数据
     * @param {string} key - 缓存键
     * @returns {any|null} 缓存数据或null
     */
    static getCache(key) {
        try {
            const itemStr = localStorage.getItem(`okx_cache_${key}`);
            if (!itemStr) return null;
            
            const item = JSON.parse(itemStr);
            if (Date.now() > item.expiry) {
                localStorage.removeItem(`okx_cache_${key}`);
                return null;
            }
            
            return item.data;
        } catch (error) {
            console.warn('缓存获取失败:', error);
            return null;
        }
    }

    /**
     * 清除缓存
     * @param {string} key - 缓存键，不传则清除所有缓存
     */
    static clearCache(key = null) {
        try {
            if (key) {
                localStorage.removeItem(`okx_cache_${key}`);
            } else {
                // 清除所有以okx_cache_开头的缓存
                Object.keys(localStorage).forEach(k => {
                    if (k.startsWith('okx_cache_')) {
                        localStorage.removeItem(k);
                    }
                });
            }
        } catch (error) {
            console.warn('缓存清除失败:', error);
        }
    }

    /**
     * 表单验证工具
     */
    static validators = {
        /**
         * 验证策略名称
         * @param {string} name - 策略名称
         * @returns {string|null} 错误信息或null
         */
        validateStrategyName(name) {
            if (!name || name.trim().length === 0) {
                return '策略名称不能为空';
            }
            if (name.trim().length < 2) {
                return '策略名称至少需要2个字符';
            }
            if (name.trim().length > 50) {
                return '策略名称不能超过50个字符';
            }
            return null;
        },

        /**
         * 验证交易对
         * @param {string} pair - 交易对
         * @returns {string|null} 错误信息或null
         */
        validateTradingPair(pair) {
            if (!pair || pair.trim().length === 0) {
                return '交易对不能为空';
            }
            if (!pair.includes('-')) {
                return '交易对格式错误，请使用"币种-USDT"格式，例如: BTC-USDT';
            }
            const parts = pair.split('-');
            if (parts.length !== 2 || parts[0].length === 0 || parts[1].length === 0) {
                return '交易对格式错误，请使用"币种-USDT"格式';
            }
            return null;
        },

        /**
         * 验证数字范围
         * @param {number} value - 数值
         * @param {number} min - 最小值
         * @param {number} max - 最大值
         * @param {string} fieldName - 字段名称
         * @returns {string|null} 错误信息或null
         */
        validateNumberRange(value, min, max, fieldName) {
            if (value === null || value === undefined) {
                return `${fieldName}不能为空`;
            }
            if (value < min) {
                return `${fieldName}不能小于${min}`;
            }
            if (value > max) {
                return `${fieldName}不能大于${max}`;
            }
            return null;
        }
    };

    /**
     * 防抖函数
     * @param {Function} func - 要防抖的函数
     * @param {number} wait - 等待时间(毫秒)
     * @returns {Function} 防抖后的函数
     */
    static debounce(func, wait) {
        let timeout;
        return function executedFunction(...args) {
            const later = () => {
                clearTimeout(timeout);
                func(...args);
            };
            clearTimeout(timeout);
            timeout = setTimeout(later, wait);
        };
    }

    /**
     * 节流函数
     * @param {Function} func - 要节流的函数
     * @param {number} limit - 限制时间(毫秒)
     * @returns {Function} 节流后的函数
     */
    static throttle(func, limit) {
        let inThrottle;
        return function(...args) {
            if (!inThrottle) {
                func.apply(this, args);
                inThrottle = true;
                setTimeout(() => inThrottle = false, limit);
            }
        };
    }

    /**
     * 格式化数字
     * @param {number} num - 要格式化的数字
     * @param {number} decimals - 小数位数
     * @returns {string} 格式化后的字符串
     */
    static formatNumber(num, decimals = 2) {
        if (num === null || num === undefined) return 'N/A';
        return parseFloat(num).toFixed(decimals);
    }

    /**
     * 格式化货币
     * @param {number} amount - 金额
     * @param {string} currency - 货币符号
     * @returns {string} 格式化后的货币字符串
     */
    static formatCurrency(amount, currency = 'USDT') {
        if (amount === null || amount === undefined) return 'N/A';
        return `${this.formatNumber(amount)} ${currency}`;
    }

    /**
     * 检查网络状态
     * @returns {boolean} 是否在线
     */
    static isOnline() {
        return navigator.onLine;
    }

    /**
     * 添加网络状态监听
     * @param {Function} onlineCallback - 上线回调
     * @param {Function} offlineCallback - 离线回调
     */
    static addNetworkListener(onlineCallback, offlineCallback) {
        window.addEventListener('online', () => {
            CommonUtils.showToast('网络连接已恢复', 'success');
            if (onlineCallback) onlineCallback();
        });

        window.addEventListener('offline', () => {
            CommonUtils.showToast('网络连接已断开', 'warning');
            if (offlineCallback) offlineCallback();
        });
    }
}

// 数据管理类
class DataManager {
    /**
     * 获取仪表板数据
     * @returns {Promise<any>} 仪表板数据
     */
    static async getDashboardData() {
        const cacheKey = 'dashboard_data';
        
        // 尝试从缓存获取
        const cachedData = CommonUtils.getCache(cacheKey);
        if (cachedData) {
            return cachedData;
        }
        
        // 从API获取
        try {
            const data = await CommonUtils.fetchWithErrorHandling('/api/dashboard_data');
            CommonUtils.setCache(cacheKey, data, 60000); // 缓存1分钟
            return data;
        } catch (error) {
            throw error;
        }
    }

    /**
     * 强制刷新仪表板数据
     * @returns {Promise<any>} 仪表板数据
     */
    static async refreshDashboardData() {
        CommonUtils.clearCache('dashboard_data');
        return await this.getDashboardData();
    }
}

// 初始化函数
function initCommonUtils() {
    // 添加网络状态监听
    CommonUtils.addNetworkListener(
        () => {
            // 网络恢复时的操作
            console.log('网络已恢复');
        },
        () => {
            // 网络断开时的操作
            console.log('网络已断开');
        }
    );

    // 全局错误处理
    window.addEventListener('error', (event) => {
        console.error('全局错误详情:', {
            message: event.message,
            filename: event.filename,
            lineno: event.lineno,
            colno: event.colno,
            error: event.error,
            errorStack: event.error ? event.error.stack : '无堆栈信息'
        });
        CommonUtils.showToast('发生未知错误，请刷新页面重试', 'error');
    });

    // 未处理的Promise rejection
    window.addEventListener('unhandledrejection', (event) => {
        console.error('未处理的Promise rejection详情:', {
            reason: event.reason,
            reasonString: String(event.reason),
            reasonStack: event.reason && event.reason.stack ? event.reason.stack : '无堆栈信息'
        });
        CommonUtils.showToast('操作失败，请重试', 'error');
    });

    console.log('CommonUtils初始化完成');
}

// 页面加载完成后初始化
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initCommonUtils);
} else {
    initCommonUtils();
}

// 导出到全局作用域
window.CommonUtils = CommonUtils;
window.DataManager = DataManager;
