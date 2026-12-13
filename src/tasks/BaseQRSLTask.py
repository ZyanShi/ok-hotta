import time

from ok import BaseTask, Box, TaskDisabledException
from src.config import main_page_color_option, chest_threshold_option, key_config_option
from src.tasks.nanyin_marker import find_nanyin_markers, nanyin_template_usable


class BaseQRSLTask(BaseTask):
    """QRSL游戏专用基础任务类"""

    CHEST_NAMES = ['chest1', 'chest2', 'chest3', 'chest4']
    ENTER_TEAM_COORDS = (1900, 320)
    AUTO_COMBAT_COORDS = (1160, 930)
    EXIT_CHECK_COORDS = (267, 65)
    MAIN_PAGE_COORDS = (22, 63)
    TARGET_CHECK_COORDS = (863, 1028)
    REF_RESOLUTION = (1920, 1080)
    TARGET_CHECK_COLOR = (236, 236, 236)
    # 南音标记模板不可用的提示只打一次
    _nanyin_template_warned = False

    @property
    def TARGET_COLOR_BGR(self):
        """动态获取主页面颜色，UI修改后即时生效"""
        try:
            color_config = self.get_global_config(main_page_color_option)
            bgr_str = color_config.get('主页面颜色(BGR)', '237,166,62')
            parts = [int(p.strip()) for p in bgr_str.split(',')]
            if len(parts) == 3:
                return tuple(parts)
        except Exception:
            pass
        return (237, 166, 62)  # 默认值

    @property
    def CHEST_THRESHOLD(self):
        try:
            cfg = self.get_global_config(chest_threshold_option)
            return float(cfg.get('宝箱阈值', 0.6))
        except Exception:
            return 0.6

    def _get_scaled_coordinates(self, ref_x, ref_y):
        frame = self.frame
        if frame is None:
            return ref_x, ref_y
        height, width = frame.shape[:2]
        scale_x = width / self.REF_RESOLUTION[0]
        scale_y = height / self.REF_RESOLUTION[1]
        return int(ref_x * scale_x), int(ref_y * scale_y)

    # ---------- 通用小工具（原先散落在各任务里，合并到基类） ----------

    def _click_to_activate(self, x, y, wait=0.1):
        """长按/滑动之前先点一下画面中心。

        幻塔需要一次真实鼠标点击才会捕获指针，否则后面的长按不生效。
        所以每次长按前都要点，不能只在任务开始时点一次。
        """
        self.log_info("单击屏幕中心激活窗口")
        try:
            self.mouse_down(x, y, key='left')
            self.mouse_up(key='left')
        except Exception:
            try:
                self.mouse_up(key='left')
            except Exception:
                pass
            raise
        if wait > 0:
            time.sleep(wait)

    def _get_screen_center(self):
        """获取画面中心坐标，优先用缓存帧，不主动截图。

        后台线程刚启动时调用 next_frame() 可能因截图竞争连续失败（每次约 0.7 秒），
        会造成“按完 W 后迟迟不按源器”的空等。这里优先用缓存帧计算中心，
        只有缓存帧也没有时才真正截图。
        """
        frame = self.frame
        if frame is None:
            frame = self.next_frame()
        if frame is None:
            return None
        height, width = frame.shape[:2]
        return width // 2, height // 2

    def _sleep_with_check(self, seconds, interval=0.2, use_time_sleep=False):
        """分段 sleep，每段前检查停止。

        use_time_sleep=True 时用 time.sleep，不受 executor pause 影响（适合后台战斗线程）；
        use_time_sleep=False 时用 self.sleep，会随窗口不可见 / executor pause 阻塞。
        """
        elapsed = 0
        while elapsed < seconds:
            self._check_stopped()
            remaining = min(interval, seconds - elapsed)
            if use_time_sleep:
                time.sleep(remaining)
            else:
                self.sleep(remaining)
            elapsed += remaining

    def _get_source_key(self):
        try:
            return self.get_global_config(key_config_option).get('源器键1', 'x')
        except Exception:
            self.log_debug("读取全局源器键1失败，使用默认值 'x'")
            return 'x'

    @property
    def _source_key(self):
        return self._get_source_key()

    def _get_source_key2(self):
        try:
            return self.get_global_config(key_config_option).get('源器键2', 'c')
        except Exception:
            self.log_debug("读取全局源器键2失败，使用默认值 'c'")
            return 'c'

    def _get_skill_key(self):
        try:
            return self.get_global_config(key_config_option).get('技能键', 'e')
        except Exception:
            self.log_debug("读取全局技能键失败，使用默认值 'e'")
            return 'e'

    @property
    def _skill_key(self):
        return self._get_skill_key()

    def _get_weapon_key(self):
        """切武器键，统一走全局「游戏按键配置」，默认 '2'；空值也回落到默认。"""
        try:
            key = self.get_global_config(key_config_option).get('武器键', '2')
            key = '' if key is None else str(key).strip()
            return key or '2'
        except Exception:
            self.log_debug("读取全局武器键失败，使用默认值 '2'")
            return '2'

    @property
    def _weapon_key(self):
        return self._get_weapon_key()

    def _wait_and_click_feature(self, feature_name, timeout, after_sleep=0, box=None, raise_if_not_found=False):
        """等待特征图片出现并点击；超时返回 False，raise_if_not_found=True 时抛异常。"""
        found_box = self.wait_feature(feature_name, time_out=timeout, raise_if_not_found=False, box=box)
        if found_box:
            self.log_info(f"找到并点击 [{feature_name}]")
            self._click_box_safe(found_box)
            if after_sleep > 0:
                self._sleep_with_check(after_sleep)
            return True
        self.log_error(f"等待 [{feature_name}] 超时{timeout}秒")
        if raise_if_not_found:
            raise Exception(f"找不到特征 {feature_name}")
        return False

    def find_nanyin_marker(self, frame=None, threshold=0.55, box=None):
        """找地图上的南音传送标记（金色钥匙+锁），返回 Box 列表（分数高的在前）。

        用「金色掩膜 + masked NCC」只比较图标自身的像素，地图底色/地形/迷雾
        不参与计算，所以不会像普通模板匹配那样被背景色带偏。
        找不到、模板缺失、或识别过程出任何异常，都返回空列表，让调用方走
        原来的"点屏幕中心"兜底，不会打断任务流程。
        """
        if frame is None:
            try:
                frame = self.next_frame()
            except Exception as e:
                self.log_debug(f"南音传送：取帧失败，按未找到处理: {e}")
                return []
        if frame is None:
            return []
        height, width = frame.shape[:2]
        offset_x, offset_y = 0, 0
        search = frame
        if box is not None:
            offset_x = max(0, int(box.x))
            offset_y = max(0, int(box.y))
            offset_x2 = min(width, offset_x + int(box.width))
            offset_y2 = min(height, offset_y + int(box.height))
            if offset_x2 - offset_x < 32 or offset_y2 - offset_y < 32:
                return []
            search = frame[offset_y:offset_y2, offset_x:offset_x2]
        feature = None
        try:
            feature = self.get_feature_by_name('nanyintp')
        except Exception as e:
            self.log_debug(f"读取 nanyintp 模板失败: {e}")
        if feature is None and box is None:
            # 极少数情况下 executor 还没缓存帧，抓一帧再取一次
            self.next_frame()
            try:
                feature = self.get_feature_by_name('nanyintp')
            except Exception:
                feature = None
        template = getattr(feature, 'mat', None)
        if template is None:
            return []
        usable, reason = nanyin_template_usable(template)
        if not usable:
            if not self._nanyin_template_warned:
                self._nanyin_template_warned = True
                self.log_warning("南音传送：nanyintp 模板不完整，请重新标注整个钥匙图标")
                self.log_debug(f"南音传送：模板不可用原因 - {reason}")
            try:
                return self.find_feature('nanyintp', box=Box(0, 0, width, height), threshold=0.75)
            except Exception as e:
                self.log_debug(f"南音传送：旧模板匹配异常，按未找到处理: {e}")
                return []
        try:
            # return_below：没到阈值也把最高分带回来，便于排查识别情况
            markers = find_nanyin_markers(search, template, threshold=threshold, max_results=3,
                                   return_below=True)
        except Exception as e:
            # 任何异常都按"没找到"处理，让调用方走原来的"点屏幕中心"兜底，
            # 绝不让识别问题把整个南音流程抛异常打断
            self.log_debug(f"南音传送：识别异常，按未找到处理: {e}")
            return []
        if not markers:
            return []
        best = markers[0]
        if best.score < threshold:
            self.log_debug(f"南音传送：标记相似度 {best.score:.2f}，低于阈值 {threshold:.2f}")
            return []
        if best.partial:
            self.log_info("南音传送：标记被遮挡，按可见部分定位")
        else:
            self.log_info("南音传送：找到地图标记")
        self.log_debug(f"南音传送：标记相似度 {best.score:.2f}")
        return [Box(m.x + offset_x, m.y + offset_y, m.w, m.h, m.score, 'nanyintp')
                for m in markers if m.score >= threshold]

    def _execute_atomic_operation(self, operation_func):
        try:
            operation_func()
            return True
        except TaskDisabledException:
            raise
        except Exception as e:
            self.log_error(f"操作失败: {e}")
            return False

    def _click_safe(self, x, y, **kwargs):
        def operation():
            self.click(x, y, **kwargs)
        return self._execute_atomic_operation(operation)

    def _click_box_safe(self, box, **kwargs):
        def operation():
            self.click_box(box, **kwargs)
        return self._execute_atomic_operation(operation)

    def _click_with_alt(self, x, y, alt_down_delay=0.8, click_delay=1.5, alt_key='alt'):
        def operation():
            self.send_key_down(alt_key)
            self.sleep(alt_down_delay)
            self._click_safe(x, y, move_back=True, down_time=0.01, interval=0.4)
            self.sleep(click_delay)
            self.send_key_up(alt_key)
        return self._execute_atomic_operation(operation)

    def _is_white_color(self, pixel_bgr, tolerance=10):
        return all(245 <= color <= 255 for color in pixel_bgr)

    def _color_similar(self, color1, color2, tolerance=30):
        return sum(abs(int(color1[i]) - int(color2[i])) for i in range(3)) < tolerance

    def check_exit_button_color(self):
        frame = self.frame
        if frame is None:
            return False
        check_x, check_y = self._get_scaled_coordinates(*self.EXIT_CHECK_COORDS)
        height, width = frame.shape[:2]
        if check_y >= height or check_x >= width:
            return False
        pixel_color = frame[check_y, check_x]
        return self._is_white_color(pixel_color)

    def check_target_color(self):
        frame = self.frame
        if frame is None:
            return False
        target_x, target_y = self._get_scaled_coordinates(*self.TARGET_CHECK_COORDS)
        height, width = frame.shape[:2]
        if target_y >= height or target_x >= width:
            return False
        pixel_color = frame[target_y, target_x]
        return self._color_similar(pixel_color, self.TARGET_CHECK_COLOR, tolerance=10)

    def wait_for_exit_button_white(self, timeout=60):
        self.log_info(f"等待进入副本，超时{timeout}秒")
        start_time = time.time()
        while time.time() - start_time < timeout:
            self._check_stopped()
            if self.check_exit_button_color():
                self.log_info("成功进入副本")
                return True
            self.sleep(0.5)
        self.log_error("等待进入副本超时")
        return False

    def wait_for_target_color(self, timeout):
        self.log_info(f"等待目标颜色出现，超时{timeout}秒")
        start_time = time.time()
        while time.time() - start_time < timeout:
            self._check_stopped()
            if self.check_target_color():
                self.log_info("检测到目标颜色")
                return True
            self.sleep(0.5)
        self.log_error("等待目标颜色超时")
        return False

    def enter_team(self, alt_down_delay=0.8, click_delay=1, alt_key='alt'):
        target_x, target_y = self._get_scaled_coordinates(*self.ENTER_TEAM_COORDS)
        for attempt in range(10):
            self._check_stopped()
            success = self._click_with_alt(target_x, target_y, alt_down_delay, click_delay, alt_key)
            if not success:
                continue
            self.sleep(1)
            attend_box = self.find_one('attend', threshold=0.75)
            if attend_box:
                self.sleep(0.5)
                return True, attend_box
            else:
                self.sleep(1)
        self.log_error("进入队伍失败")
        return False, None

    def start_auto_combat(self, alt_down_delay=0.8, click_delay=1.5, alt_key='alt'):
        target_x, target_y = self._get_scaled_coordinates(*self.AUTO_COMBAT_COORDS)
        success = self._click_with_alt(target_x, target_y, alt_down_delay, click_delay, alt_key)
        return success

    def enter_dungeon(self):
        self.log_info("开始进入副本流程")
        success, attend_box = self.enter_team(alt_down_delay=0.8, click_delay=1)
        if not success or not attend_box:
            self.log_error("进入队伍失败，无法继续进入副本")
            return False
        self.log_info("点击参加按钮")
        self._click_box_safe(attend_box, after_sleep=1)
        enter_box = self.wait_feature('enter', time_out=10, threshold=0.75)
        if not enter_box:
            self.log_error("未找到进入按钮")
            return False
        self._click_box_safe(enter_box, after_sleep=0.5)
        return self.wait_for_exit_button_white(timeout=60)

    def exit_dungeon(self):
        frame = self.frame
        if frame is None:
            return False
        check_x, check_y = self._get_scaled_coordinates(*self.EXIT_CHECK_COORDS)
        pixel_color = frame[check_y, check_x]
        if not self._is_white_color(pixel_color):
            return False
        if not self._click_with_alt(check_x, check_y, alt_down_delay=0.8, click_delay=1.5):
            return False
        confirm_box = self.wait_feature('confirm', time_out=10, threshold=0.7)
        if confirm_box:
            confirm_center = confirm_box.center()
            if self._click_with_alt(confirm_center[0], confirm_center[1], alt_down_delay=0.8, click_delay=1.5):
                self.sleep(10)
                return True
        return False

    def is_main_page(self):
        max_attempts = 30
        attempts = 0
        while attempts < max_attempts:
            self._check_stopped()
            attempts += 1
            frame = self.frame
            if frame is None:
                self.sleep(1)
                continue
            height, width = frame.shape[:2]
            current_x, current_y = self._get_scaled_coordinates(*self.MAIN_PAGE_COORDS)
            pixel_color = frame[current_y, current_x]
            if self._color_similar(pixel_color, self.TARGET_COLOR_BGR):
                self.sleep(2)
                return True
            back_box = self.find_one('back', threshold=0.75)
            if back_box:
                self._click_box_safe(back_box, after_sleep=2)
                self.next_frame()
                continue
            cancel_box = self.find_one('cancel', threshold=0.75)
            if cancel_box:
                self._click_box_safe(cancel_box, after_sleep=2)
                self.next_frame()
                continue
            # 复活按钮：识别到就点它，然后继续确认主页面
            # 图片资源还没加时 find_one 可能找不到，这里容错跳过
            try:
                respawn_box = self.find_one('respawn', threshold=0.75)
            except Exception:
                respawn_box = None
            if respawn_box:
                self.log_info("检测到 respawn，点击复活")
                self._click_box_safe(respawn_box, after_sleep=2)
                self.next_frame()
                continue
            check_x, check_y = self._get_scaled_coordinates(*self.EXIT_CHECK_COORDS)
            pixel_color = frame[check_y, check_x]
            if self._is_white_color(pixel_color):
                self.exit_dungeon()
                self.sleep(10)
                self.next_frame()
                continue
            # 登录按钮：先于 ESC 检测，避免 ESC 把登录界面关掉
            try:
                login_box = self.find_one('login', threshold=0.75)
            except Exception:
                login_box = None
            if login_box:
                self.log_info("检测到 login，点击登录")
                self._click_box_safe(login_box, after_sleep=2)
                self.next_frame()
                continue
            self.back(after_sleep=2)
            self.next_frame()
        return False

    def wait_any_chest(self, time_out=30):
        start_time = time.time()
        while time.time() - start_time < time_out:
            self._check_stopped()
            frame = self.frame
            if frame is None:
                self.sleep(0.5)
                continue
            height, width = frame.shape[:2]
            full_box = Box(0, 0, width, height)
            for name in self.CHEST_NAMES:
                result = self.find_feature(name, box=full_box, threshold=self.CHEST_THRESHOLD)
                if result:
                    return result[0]
            self.sleep(1)
        return None

    def approach_chest(self, max_walk_time=60):
        target_chest = self.wait_any_chest(time_out=30)
        if target_chest is None:
            return False
        start_time = time.time()
        chest_disappear_count = 0
        last_key_press_time = 0
        key_press_interval = 0.15
        locked_chest_type = None
        try:
            while time.time() - start_time < max_walk_time:
                self._check_stopped()
                current_time = time.time()
                if self.find_one('opened chest', threshold=0.7):
                    self.sleep(0.5)
                    return True
                if current_time - last_key_press_time < key_press_interval:
                    self.sleep(0.05)
                    continue
                frame = self.frame
                if frame is None:
                    continue
                height, width = frame.shape[:2]
                full_box = Box(0, 0, width, height)
                screen_center_x = width // 2
                current_chest = None
                if locked_chest_type:
                    results = self.find_feature(locked_chest_type, box=full_box, threshold=self.CHEST_THRESHOLD)
                    if results:
                        current_chest = results[0] if len(results) == 1 else self._get_closest_box(results, target_chest)
                if current_chest is None:
                    for name in self.CHEST_NAMES:
                        results = self.find_feature(name, box=full_box, threshold=self.CHEST_THRESHOLD)
                        if results:
                            locked_chest_type = name
                            current_chest = results[0] if len(results) == 1 else self._get_closest_box(results, target_chest)
                            break
                if current_chest is None:
                    chest_disappear_count += 1
                    if chest_disappear_count >= 5:
                        current_chest = self._reacquire_chest()
                        if current_chest is None:
                            return False
                else:
                    chest_disappear_count = 0
                if current_chest is None:
                    # 这一帧没看到宝箱：先等待，连续 5 帧看不到才重新获取
                    self.sleep(0.1)
                    continue
                target_chest = current_chest
                chest_x, chest_y = target_chest.center()
                if not self._adjust_position(chest_x, chest_y, screen_center_x, width, height):
                    last_key_press_time = current_time
        except TaskDisabledException:
            raise
        except Exception as e:
            self.log_error(f"接近宝箱异常: {e}")
            return False
        return bool(self.find_one('opened chest', threshold=0.7))

    def _get_closest_box(self, boxes, target_box):
        last_center = target_box.center()
        distances = [abs(r.center()[0] - last_center[0]) + abs(r.center()[1] - last_center[1]) for r in boxes]
        closest_idx = distances.index(min(distances))
        return boxes[closest_idx]

    def _reacquire_chest(self):
        for _ in range(10):
            self._check_stopped()
            frame = self.frame
            if frame is None:
                continue
            height, width = frame.shape[:2]
            full_box = Box(0, 0, width, height)
            for name in self.CHEST_NAMES:
                results = self.find_feature(name, box=full_box, threshold=self.CHEST_THRESHOLD)
                if results:
                    return results[0]
            self.sleep(0.5)
        return None

    def _adjust_position(self, chest_x, chest_y, screen_center_x, width, height):
        center_tolerance = int(width * 0.05)
        center_min = screen_center_x - center_tolerance
        center_max = screen_center_x + center_tolerance
        vertical_threshold = int(height * (800 / 1080))
        left_boundary = int(width * (450 / 1920))
        right_boundary = int(width * (1470 / 1920))
        if chest_x < center_min or chest_x > center_max:
            horizontal_error = chest_x - screen_center_x
            if chest_x < left_boundary or chest_x > right_boundary:
                key = 'a' if horizontal_error < 0 else 'd'
                down_time = 1.0
            else:
                key = 'a' if horizontal_error < 0 else 'd'
                down_time = 0.1
            self._send_key_safe(key, down_time)
            return False
        if chest_y < vertical_threshold:
            self._send_key_safe('w', 1.0)
        else:
            self._send_key_safe('s', 1.0)
        return True

    def _send_key_safe(self, key, down_time=0.1):
        try:
            self.send_key_down(key)
            elapsed = 0
            interval = 0.1
            while elapsed < down_time:
                self._check_stopped()
                remaining = down_time - elapsed
                sleep_time = min(interval, remaining)
                self.sleep(sleep_time)
                elapsed += sleep_time
        finally:
            self.send_key_up(key)

    def send_key_safe(self, key, down_time=0.1):
        self._send_key_safe(key, down_time)

    def wait_for_main_page_color(self, timeout=60):
        self.log_info(f"等待主页颜色出现，超时{timeout}秒")
        start_time = time.time()
        while time.time() - start_time < timeout:
            self._check_stopped()
            frame = self.frame
            if frame is None:
                self.sleep(0.5)
                continue
            x, y = self._get_scaled_coordinates(*self.MAIN_PAGE_COORDS)
            height, width = frame.shape[:2]
            if y >= height or x >= width:
                self.sleep(0.5)
                continue
            pixel_color = frame[y, x]
            if self._color_similar(pixel_color, self.TARGET_COLOR_BGR, tolerance=30):
                self.log_info("检测到主页颜色")
                return True
            self.sleep(0.5)
        self.log_error("等待主页颜色超时")
        return False

    def _check_stopped(self):
        # 兼容旧版/其他分支的停止标记
        if hasattr(self, 'disabled') and self.disabled:
            raise TaskDisabledException("任务已被用户停止")
        if hasattr(self, '_disabled') and self._disabled:
            raise TaskDisabledException("任务已被用户停止")
        if hasattr(self, 'is_disabled') and self.is_disabled():
            raise TaskDisabledException("任务已被用户停止")
        # ok 框架真正的停用标记是 _enabled（用户点“停止”时调用 disable() 置为 False）。
        # 之前这里只检查上面三个不存在的属性，导致 _check_stopped() 是个空函数，
        # 所有依赖它的循环都不会因停止而中断。
        if getattr(self, 'enabled', None) is False:
            raise TaskDisabledException("任务已被用户停止")