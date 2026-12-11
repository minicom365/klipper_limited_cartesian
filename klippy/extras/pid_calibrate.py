# -*- coding: utf-8 -*-
# Calibration of heater PID settings
#
# Copyright (C) 2016-2018  Kevin O'Connor <kevin@koconnor.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
# [EN] Architecture Spec: Table-driven PID autotuning (PID_ALGORITHMS) with
# pre-heating gcmd validation, avoiding duplicate Ziegler-Nichols fallbacks.
# [KO] 아키텍처 명세: 중복 Ziegler-Nichols 폴백을 배제한 계수 테이블(PID_ALGORITHMS) 및
# 히터 가열 전 선행 파라미터 검증 구조.
import math, logging
from . import heaters

class PIDCalibrate:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.printer.register_event_handler("klippy:connect",
                                            self._handle_connect)
    def _handle_connect(self):
        gcode = self.printer.lookup_object('gcode')
        pheaters = self.printer.lookup_object('heaters')
        all_heaters = pheaters.get_all_heaters()
        for name in all_heaters:
            short_name = name.split()[-1]
            gcode.register_mux_command('PID_CALIBRATE', 'HEATER', short_name,
                                       self.cmd_PID_CALIBRATE,
                                       desc=self.cmd_PID_CALIBRATE_help)
    cmd_PID_CALIBRATE_help = "Run PID calibration test"
    def cmd_PID_CALIBRATE(self, gcmd):
        heater_name = gcmd.get('HEATER')
        targets = []

        if gcmd.get('TARGETS', None) is not None:
            targets = [
                float(x)
                for x in gcmd.get('TARGETS').split(',')
                if x.strip()
            ][:20]
            if len(targets) < 2:
                raise gcmd.error("You must specify minimum two temp targets")
        else:
            targets = [gcmd.get_float('TARGET')]

        write_file = gcmd.get_int('WRITE_FILE', 0)
        algo = gcmd.get('ALGORITHM', 'classic-zn').strip().lower()
        if algo not in PID_ALGORITHMS:
            raise gcmd.error(
                "Unknown ALGORITHM '%s' (valid: %s)"
                % (algo, ', '.join(sorted(PID_ALGORITHMS.keys()))))
        pheaters = self.printer.lookup_object('heaters')
        heater = pheaters.lookup_heater(heater_name)
        self.printer.lookup_object('toolhead').get_last_move_time()

        results = []

        for target in targets:
            calibrate = ControlAutoTune(heater, target, algo)
            old_control = heater.set_control(calibrate)
            try:
                pheaters.set_temperature(heater, target, True)
            except self.printer.command_error as e:
                heater.set_control(old_control)
                raise
            heater.set_control(old_control)
            if write_file:
                calibrate.write_file('/tmp/heattest_%.0f.txt' % target)
            if calibrate.check_busy(0., 0.):
                raise gcmd.error("pid_calibrate interrupted")

            Kp, Ki, Kd = calibrate.calc_final_pid()
            results.append((target, Kp, Ki, Kd))

        # Store results for SAVE_CONFIG
        cfgname = heater.get_name()
        configfile = self.printer.lookup_object('configfile')
        configfile.set(cfgname, 'control', 'pid')

        if len(results) == 1:
            for i in range(20):
                configfile.remove_option(cfgname, 'pid_table_%d' % i)
            Kp, Ki, Kd = results[0][1:]
            configfile.set(cfgname, 'pid_Kp', "%.3f" % (Kp,))
            configfile.set(cfgname, 'pid_Ki', "%.3f" % (Ki,))
            configfile.set(cfgname, 'pid_Kd', "%.3f" % (Kd,))
        else:
            configfile.remove_option(cfgname, 'pid_Kp')
            configfile.remove_option(cfgname, 'pid_Ki')
            configfile.remove_option(cfgname, 'pid_Kd')
            for i in range(len(results), 20):
                configfile.remove_option(cfgname, 'pid_table_%d' % i)

            for i, (temp, Kp, Ki, Kd) in enumerate(results):
                configfile.set(cfgname, 'pid_table_%d' % i,
                        "%.1f:%.3f:%.3f:%.3f" % (temp, Kp, Ki, Kd))

        # Log and report results
        msg_lines = []
        for i, (temp, Kp, Ki, Kd) in enumerate(results):
            logging.info(
                "Autotune (%s) %.1f C: Kp=%.3f Ki=%.3f Kd=%.3f",
                algo, temp, Kp, Ki, Kd
            )
            msg_lines.append(
                "%.0f C: Kp=%.3f Ki=%.3f Kd=%.3f" % (temp, Kp, Ki, Kd)
            )

        gcmd.respond_info(
            "PID parameters (%s):\n%s\n"
            "The SAVE_CONFIG command will update the printer config file "
            "with these parameters and restart the printer."
            % (algo, '\n'.join(msg_lines))
        )

TUNE_PID_DELTA = 2.5

# (Kp factor, Ti factor, Td factor) relative to (Ku, Tu)
PID_ALGORITHMS = {
    'classic-zn': (0.6, 0.5, 0.125),        # Original 1942 Ziegler-Nichols
    'tyreus-luyben': (0.31, 2.2, 1. / 6.3), # Conservative, low overshoot
    'no-overshoot': (0.2, 0.5, 0.33),       # Pesen no-overshoot
    'fast': (1.5, 0.4, 0.04),               # Fast response (high Kp, low Td)
}

class ControlAutoTune:
    def __init__(self, heater, target, algo='classic-zn'):
        self.heater = heater
        self.heater_max_power = heater.get_max_power()
        self.calibrate_temp = target
        self.algo = algo
        # Heating control
        self.heating = False
        self.peak = 0.
        self.peak_time = 0.
        # Peak recording
        self.peaks = []
        # Sample recording
        self.last_pwm = 0.
        self.pwm_samples = []
        self.temp_samples = []
    # Heater control
    def set_pwm(self, read_time, value):
        if value != self.last_pwm:
            self.pwm_samples.append(
                (read_time + self.heater.get_pwm_delay(), value))
            self.last_pwm = value
        return value
    def temperature_update(self, read_time, temp, target_temp):
        self.temp_samples.append((read_time, temp))
        # Check if the temperature has crossed the target and
        # enable/disable the heater if so.
        if self.heating and temp >= target_temp:
            self.heating = False
            self.check_peaks()
            self.heater.alter_target(self.calibrate_temp - TUNE_PID_DELTA)
        elif not self.heating and temp <= target_temp:
            self.heating = True
            self.check_peaks()
            self.heater.alter_target(self.calibrate_temp)
        # Check if this temperature is a peak and record it if so
        if self.heating:
            pwm_value = self.set_pwm(read_time, self.heater_max_power)
            if temp < self.peak:
                self.peak = temp
                self.peak_time = read_time
        else:
            pwm_value = self.set_pwm(read_time, 0.)
            if temp > self.peak:
                self.peak = temp
                self.peak_time = read_time
        return pwm_value
    def check_busy(self, smoothed_temp, target_temp):
        if self.heating or len(self.peaks) < 12:
            return True
        return False
    # Analysis
    def check_peaks(self):
        self.peaks.append((self.peak_time, self.peak))
        if self.heating:
            self.peak = 9999999.
        else:
            self.peak = -9999999.
        if len(self.peaks) < 4:
            return
        self.calc_pid(len(self.peaks)-1)
    def calc_pid(self, pos):
        temp_diff = self.peaks[pos][1] - self.peaks[pos-1][1]
        time_diff = self.peaks[pos][0] - self.peaks[pos-2][0]
        # Use Astrom-Hagglund method to estimate Ku and Tu
        amplitude = .5 * abs(temp_diff)
        power_amplitude = .5 * self.heater_max_power
        Ku = 4. * power_amplitude / (math.pi * amplitude)
        Tu = time_diff
        # Generate PID parameters using selected tuning algorithm
        kp_factor, ti_factor, td_factor = PID_ALGORITHMS[self.algo]
        Ti = ti_factor * Tu
        Td = td_factor * Tu
        Kp = kp_factor * Ku * heaters.PID_PARAM_BASE
        Ki = Kp / Ti
        Kd = Kp * Td
        logging.info("Autotune (%s): raw=%f/%f Ku=%f Tu=%f  Kp=%f Ki=%f Kd=%f",
                     self.algo, temp_diff, self.heater_max_power, Ku, Tu,
                     Kp, Ki, Kd)
        return Kp, Ki, Kd

    def calc_final_pid(self):
        cycle_times = [(self.peaks[pos][0] - self.peaks[pos-2][0], pos)
                       for pos in range(4, len(self.peaks))]
        midpoint_pos = sorted(cycle_times)[len(cycle_times)//2][1]
        return self.calc_pid(midpoint_pos)
    # Offline analysis helper
    def write_file(self, filename):
        pwm = ["pwm: %.3f %.3f" % (time, value)
               for time, value in self.pwm_samples]
        out = ["%.3f %.3f" % (time, temp) for time, temp in self.temp_samples]
        f = open(filename, "w")
        f.write('\n'.join(pwm + out))
        f.close()

def load_config(config):
    return PIDCalibrate(config)
