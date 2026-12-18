// SPDX-License-Identifier: GPL-3.0-only
#pragma once
// Wake-button pin handling for deep sleep (included via esphome: includes:).
// ESPHome's esp32_ext1_wakeup enables the wake mask but not pull resistors; the buttons pull
// to GND, so keep RTC pull-ups on during sleep or the pins float and wake the board at random.
#include "driver/rtc_io.h"
#include "esp_sleep.h"

static const gpio_num_t EPD_WAKE_PINS[] = {GPIO_NUM_0 /* BOOT */, GPIO_NUM_18 /* PWR */};

inline void epd_wake_pins_for_sleep() {
  esp_sleep_pd_config(ESP_PD_DOMAIN_RTC_PERIPH, ESP_PD_OPTION_ON);  // keeps the pull-ups powered
  for (gpio_num_t p : EPD_WAKE_PINS) {
    rtc_gpio_pulldown_dis(p);
    rtc_gpio_pullup_en(p);
  }
}

inline void epd_wake_pins_after_wake() {
  for (gpio_num_t p : EPD_WAKE_PINS) {
    gpio_hold_dis(p);
    if (rtc_gpio_is_valid_gpio(p))
      rtc_gpio_deinit(p);  // back to the digital GPIO matrix for the button binary_sensors
  }
}

// Which button woke us: 0 = none/timer/power-on, 1 = PWR, 2 = BOOT
inline int epd_wake_button() {
  if (esp_sleep_get_wakeup_cause() != ESP_SLEEP_WAKEUP_EXT1)
    return 0;
  uint64_t st = esp_sleep_get_ext1_wakeup_status();
  if (st & (1ULL << GPIO_NUM_0))
    return 2;
  if (st & (1ULL << GPIO_NUM_18))
    return 1;
  return 0;
}
