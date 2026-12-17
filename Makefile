TARGET := iphone:clang:16.5:14.0
ARCHS = arm64
INSTALL_TARGET_PROCESSES = WeChat

THEOS_PACKAGE_SCHEME = rootless

include $(THEOS)/makefiles/common.mk

TWEAK_NAME = HBWxRobot
HBWxRobot_FILES = Tweak.xm
HBWxRobot_FRAMEWORKS = Foundation UIKit AVFoundation Network
HBWxRobot_CFLAGS = -fobjc-arc

include $(THEOS_MAKE_PATH)/tweak.mk
