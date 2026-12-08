# #多线程法
# import _thread
# from HAL.PID_Plus import IncrementalController
# # from Extensions.read_r134a import read_record
# # from Sensor.read_sensors import reads
# # from EXV.EXV import step
# import time
# class ValveController:
#     def __init__(self,cycle=0.5,init_position=0.0):

#         self.valve_position = init_position
#         self.pending_delta = 0.0
#         self.valve_statue = False
#         self.cycle_pid = cycle
#         self.running = True
#         self.lock = _thread.allocate_lock()
#         _thread.start_new_thread(self.worker, ())

#     def run_valva(self,valve):
#         if valve>=0:
#             valve*=5
#             print(valve)
#             # step(round(valve),40,1,0,"PB7",4,2)
#         else:
#             valve*=5
#             print(valve)
#             # step(round(abs(valve)),40,0,0,"PB7",4,2)

#     def get_delta(self,pid_value):
#         with self.lock:
#             self.pending_delta += pid_value

#     def worker(self):
#         """后台线程，不停检查是否需要执行 step()"""
#         while self.running:
#             with self.lock:
#                 pid_value = self.pending_delta
#                 if abs(pid_value) < 0.01:
#                     pid_value = 0
#                 else:
#                     self.pending_delta = 0

#             if pid_value != 0:
#                 # 执行真实动作（阻塞）
#                 self.run_valva(pid_value)
#                 # 每次动作完成后更新开度
#                 with self.lock:
#                     self.valve_position += pid_value

#             else:
#                 time.sleep(0.01)

#     def stop(self):
#         self.running = False

# EXV/exv_ctrl.py
# PID计算 + 阀门队列调度
# main.py 只调用 set_controller() 和 run()

import uasyncio as asyncio
import EXV.EXV as exv
import Board.state as state
# B6/D-8：过热度质量门禁年龄阈值与 Sensor/validate.py 单一来源
from Sensor.validate import FRESHNESS_MS_GLOBAL

# ─── 模块级状态 ──────────────────────────────────────────────
_exv_ctrl     = None   # PID控制器，由main.py注入
pending_delta = 0.0    # 累积待执行增量
valve_busy    = False  # 阀门忙碌标志
_synced_params = None  # 最近一次应用到控制器的屏幕参数


# ════════════════════════════════════════════════════════════
# 初始化接口
# ════════════════════════════════════════════════════════════

def set_controller(ctrl):
    """main.py 初始化PID后调用，注入控制器实例"""
    global _exv_ctrl, _synced_params
    _exv_ctrl = ctrl
    _synced_params = _controller_params()


def _controller_params():
    cp = state.control_params
    params = tuple(cp[key] for key in (
        'Kp', 'Ki', 'Kd', 'setpoint', 'deadband', 'max_delta',
        'error_threshold', 'aggr_mode', 'tau', 'T_goal'))
    if params[-1] <= 0:
        params = params[:-1] + (1e-6,)
    return params


def _sync_controller_params():
    """Apply screen changes without resetting unchanged online-tuned gains."""
    global _synced_params
    params = _controller_params()
    if params == _synced_params:
        return

    (_exv_ctrl.Kp, _exv_ctrl.Ki, _exv_ctrl.Kd,
     _exv_ctrl.setpoint, _exv_ctrl.deadband, _exv_ctrl.max_delta,
     _exv_ctrl.error_threshold, _exv_ctrl.aggr_mode,
     _exv_ctrl.tau, _exv_ctrl.T_goal) = params
    _exv_ctrl.K_aggr = 3.0 * _exv_ctrl.Kp
    _exv_ctrl._Kp0, _exv_ctrl._Ki0, _exv_ctrl._Kd0 = (
        _exv_ctrl.Kp, _exv_ctrl.Ki, _exv_ctrl.Kd)
    _synced_params = params


# ════════════════════════════════════════════════════════════
# PID采样协程（1s周期）
# ════════════════════════════════════════════════════════════

def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _manual_exv_standby_active():
    """SAFE_STOP 下经 supervisor 联锁授权的独立手动 EXV 运行许可。"""
    il = state.supervisor_interlocks
    return (
        not state.state_data[state.ST_SYSTEM_ENABLE] and
        state.sys_mode == state.MODE_SAFE_STOP and
        state.manual_params.get("MANUAL_MODE_ENABLE", 0) and
        il.get("manual_exv_standby_enable", False) and
        il["exv_enable"] and
        not state.state_data[state.ST_VALVE_FAULT]
    )


def _exv_task_enabled():
    return bool(state.state_data[state.ST_SYSTEM_ENABLE] or
                _manual_exv_standby_active())


def _sync_exv_enable():
    """总使能或手动待机许可有效时保持 EN；否则关闭 EN。"""
    enabled = _exv_task_enabled()
    exv.set_enabled(enabled)
    return enabled


def _exv_target_override():
    """
    返回非 None 表示当前应使用绝对开度目标（直接定位），None 表示跑过热度 PID。
    优先级：停机序列 > 手动模式 > 启动序列 > RUNNING 自动 PID。
    手动覆盖不要求 RUNNING，但不得干扰总停机/故障停机序列。
    """
    sys_mode = state.sys_mode
    il = state.supervisor_interlocks

    # 手动模式：0x2=1 时 EXV 受 4x223 控制；使能联锁和 STOPPING 序列优先。
    if (state.manual_params.get("MANUAL_MODE_ENABLE", 0) and
            sys_mode != state.MODE_STOPPING and il["exv_enable"]):
        return state.manual_params.get("MANUAL_EXV_PCT", 0.0)

    # 启动 / 停机序列：supervisor 通过 interlocks 下发目标开度
    if sys_mode in (state.MODE_STARTUP, state.MODE_STOPPING) and il["exv_enable"]:
        return il["exv_target_pct"]

    return None


async def pid_loop():
    global pending_delta
    while True:
        if not _sync_exv_enable():
            # Do not retain commands generated before the system was stopped.
            pending_delta = 0.0
            await asyncio.sleep_ms(1000)
            continue

        _sync_controller_params()

        target = _exv_target_override()
        if target is not None:
            # 直接定位模式：启动 / 停机 / 手动
            state.exv_target_pct = float(target)
            current = state.state_data[state.ST_VALVE_POS]
            # 绝对目标定位也按 max_delta 分段，避免一次大行程。
            delta = _clamp(target - current,
                           -_exv_ctrl.max_delta, _exv_ctrl.max_delta)
            # 阀门空闲时才下发新目标，避免覆盖正在执行的移动
            if not valve_busy:
                pending_delta = delta
                if abs(delta) >= 0.01:
                    print("[EXV] 直接定位 target=%.1f%% cur=%.1f%% delta=%+.2f" % (
                          target, current, delta))
        else:
            # RUNNING 自动：过热度 PID；目标开度镜像为当前实际开度
            state.exv_target_pct = state.state_data[state.ST_VALVE_POS]
            sh_idx = state.IDX_SUPERHEAT
            sh_q = state.sensor_quality[sh_idx]
            sh_age = state.sensor_age_ms(sh_idx)
            if sh_q != state.Q_OK or sh_age > FRESHNESS_MS_GLOBAL:
                # 质量非 OK 或数据超龄：保持当前开度，跳过 update 自然冻结积分
                print("[PID] SH 质量=%d age=%d ms，跳过本次计算（保持开度）" % (
                      sh_q, sh_age))
            else:
                sh = state.sensor_checked[sh_idx]
                delta = _exv_ctrl.update(sh)
                pending_delta += delta
                print("[PID] SH=%.2f delta=%+.2f pending=%+.2f busy=%s" % (
                      sh, delta, pending_delta, valve_busy))
        await asyncio.sleep_ms(1000)


# ════════════════════════════════════════════════════════════
# 阀门执行协程（100ms轮询）
# ════════════════════════════════════════════════════════════

async def valve_loop():
    global pending_delta, valve_busy
    while True:
        if not _sync_exv_enable():
            pending_delta = 0.0
            await asyncio.sleep_ms(100)
            continue

        # 定期归零检查（每20次动作触发）
        # await exv.check_and_rehome()

        # 保持原执行逻辑：累积增量达到 1% 且阀门空闲时取出执行。
        if abs(pending_delta) >= 1.0 and not valve_busy:
            # 取出当前所有积压，清零
            # 执行期间新delta继续累积到清零后的pending
            delta         = pending_delta
            pending_delta = 0.0
            valve_busy    = True

            steps = round(abs(delta) * exv.STEPS_PER_PCT)
            print("[Valve] 开始执行 delta=%+.2f steps=%d freq=%dHz | pos=%d步 pct=%.1f%%" % (
                  delta, steps, exv.MOVE_FREQ_HZ,
                  exv.get_position_steps(), exv.get_position_pct()))

            ok = await exv.move_delta_pct(delta)

            # 执行完成，统计绝对位置
            valve_busy = False
            pos = exv.get_position_steps()
            pct = exv.get_position_pct()

            # 同步到共享状态
            state.state_data[state.ST_VALVE_POS] = pct

            print("[Valve] 完成 | pos=%d/500步 pct=%.1f%% | 队列剩余=%+.2f" % (
                  pos, pct, pending_delta))

            if not ok:
                # 单一写者原则：只报事件（ST_VALVE_FAULT），不直接写 error_reg。
                # 由 Alarm/supervisor 通过 rules.EXV_FAULT 规则消费本事件，
                # 走延时确认 → 锁存 error_reg → 手动复位的完整链路。
                print("[Valve] 驱动器故障，上报 ST_VALVE_FAULT 事件")
                state.state_data[state.ST_VALVE_FAULT] = 1
        else:
            await asyncio.sleep_ms(100)


# ════════════════════════════════════════════════════════════
# 对外入口
# ════════════════════════════════════════════════════════════

async def run():
    """
    总使能或 supervisor 授权的手动 EXV 待机许可下启动控制循环。
    控制循环首次启动时先 homing；循环运行后切换手动模式不会重新 homing。
    main.py 在 asyncio.gather 里调用此函数
    """
    if not _sync_exv_enable():
        await asyncio.sleep_ms(100)
        return

    ok = await exv.homing()
    if not ok:
        # 单一写者原则：只报事件，不直接写 error_reg
        print("[EXV] 归零失败，上报 ST_VALVE_FAULT 事件")
        state.state_data[state.ST_VALVE_FAULT] = 1
        return

    await asyncio.gather(
        pid_loop(),
        valve_loop(),
    )
