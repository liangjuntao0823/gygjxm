TARGET := iphone:clang:16.5:14.0
ARCHS = arm64e
THEOS_PACKAGE_SCHEME =

BUNDLE_NAME = HBWxRobotWatchdogPrefs
HBWxRobotWatchdogPrefs_FILES = RootListController.m
HBWxRobotWatchdogPrefs_FRAMEWORKS = UIKit
HBWxRobotWatchdogPrefs_PRIVATE_FRAMEWORKS = Preferences
HBWxRobotWatchdogPrefs_INSTALL_PATH = /Library/PreferenceBundles
HBWxRobotWatchdogPrefs_CFLAGS = -fobjc-arc
INSTALL_TARGET_PROCESSES = Preferences

include $(THEOS)/makefiles/common.mk
include $(THEOS_MAKE_PATH)/bundle.mk
