# shell-agent - UniFFI bridge + SwiftUI app
# Created by Vetcoders (c)2026 LibraxisAI

export MACOSX_DEPLOYMENT_TARGET ?= 14.0

.PHONY: help bindings xcode app nightly nightly-smoke app-debug dmg dmg-signed notarize release

HELP_C_CYAN   := \033[36m
HELP_C_GREEN  := \033[32m
HELP_C_YELLOW := \033[33m
HELP_C_RESET  := \033[0m

bindings:
	@echo "Building vibecrafted-shell-ffi (release)..."
	@# cargo's default release strip (rust-objcopy) corrupts the .rustc metadata
	@# section of proc-macro dylibs when MACOSX_DEPLOYMENT_TARGET is below the SDK
	@# default on the Xcode-beta toolchain: the dylib signs fine but every consumer
	@# dies with E0463 "can't find crate". The release pipeline strips payloads
	@# itself (scripts/lib/macho-signing.sh), so cargo-level strip is redundant.
	@CARGO_PROFILE_RELEASE_STRIP=false cargo build -p vibecrafted-shell-ffi --release
	@./scripts/fix-dylib-install-names.sh
	@echo "Generating Swift bindings..."
	@cargo run -p vibecrafted-uniffi-bindgen -- generate --library ../target/release/libvibecrafted_shell_ffi.dylib --language swift --out-dir app/Vibecrafted/Bridge/
	@./scripts/normalize-bindings.sh app/Vibecrafted/Bridge
	@echo "Bindings ready: app/Vibecrafted/Bridge/"

xcode:
	@./scripts/generate-xcode.sh
	@echo "Xcode project generated: app/Vibecrafted.xcodeproj"

app: bindings xcode
	@echo "Building Vibecrafted.app..."
	@mkdir -p build
	@rm -rf build/Vibecrafted.app build/VibecraftedDev.app
	@set -o pipefail && xcodebuild -project app/Vibecrafted.xcodeproj -scheme Vibecrafted -configuration Debug -derivedDataPath build/DerivedData build 2>&1 | tail -20
	@BUILT_APP=$$(find build/DerivedData \( -name VibecraftedDev.app -o -name 'Vibecrafted Dev.app' -o -name Vibecrafted.app \) -type d | head -1); \
		if [ -z "$$BUILT_APP" ]; then \
			echo "ERROR: debug App bundle not found in build/DerivedData"; \
			exit 1; \
		fi; \
		rm -rf build/VibecraftedDev.app build/Vibecrafted.app; \
		cp -R "$$BUILT_APP" build/VibecraftedDev.app
	@/usr/libexec/PlistBuddy -c "Set :CFBundleIconFile Vibecrafted.icns" build/VibecraftedDev.app/Contents/Info.plist 2>/dev/null || /usr/libexec/PlistBuddy -c "Add :CFBundleIconFile string Vibecrafted.icns" build/VibecraftedDev.app/Contents/Info.plist
	@mkdir -p build/VibecraftedDev.app/Contents/Resources
	@../../scripts/build-vibecrafted-icon.sh ../../docs/presence/logo-master.png build/VibecraftedDev.app/Contents/Resources/Vibecrafted.icns
	@! find build/VibecraftedDev.app/Contents/Resources -maxdepth 1 -type f -name '*.icns' ! -name 'Vibecrafted.icns' -print -quit | grep -q .
	@./scripts/fix-dylib-install-names.sh build/VibecraftedDev.app
	@codesign --force --deep --options runtime --sign - build/VibecraftedDev.app
	@codesign --force --options runtime --entitlements app/Vibecrafted/Vibecrafted.entitlements --sign - build/VibecraftedDev.app
	@echo "App built: build/VibecraftedDev.app (io.vetcoders.vibecrafted.dev)"

NIGHTLY_NAME := Vibecrafted Nightly
NIGHTLY_APP := build/$(NIGHTLY_NAME).app
NIGHTLY_DATA := build/DerivedData-Nightly

nightly: bindings
	@VC_ENABLE_GHOSTTY_KIT=1 VC_REQUIRE_GHOSTTY_KIT=1 ./scripts/generate-xcode.sh
	@xcodebuild -project app/Vibecrafted.xcodeproj -scheme Vibecrafted -configuration Release \
		-derivedDataPath "$(CURDIR)/$(NIGHTLY_DATA)" \
		PRODUCT_NAME="$(NIGHTLY_NAME)" PRODUCT_BUNDLE_IDENTIFIER=io.vetcoders.vibecrafted.nightly \
		MARKETING_VERSION=4.7.2-dev CODE_SIGN_IDENTITY=- ENABLE_DEBUG_DYLIB=NO \
		LD_RUNPATH_SEARCH_PATHS="@executable_path/../Frameworks" build
	@rm -rf "$(NIGHTLY_APP)"
	@ditto "$(NIGHTLY_DATA)/Build/Products/Release/$(NIGHTLY_NAME).app" "$(NIGHTLY_APP)"
	@plutil -replace CFBundleDisplayName -string "$(NIGHTLY_NAME)" "$(NIGHTLY_APP)/Contents/Info.plist"
	@plutil -replace CFBundleURLTypes.0.CFBundleURLName -string "io.vetcoders.vibecrafted.nightly.run" "$(NIGHTLY_APP)/Contents/Info.plist"
	@plutil -replace CFBundleURLTypes.0.CFBundleURLSchemes.0 -string "vibecrafted-nightly" "$(NIGHTLY_APP)/Contents/Info.plist"
	@VC_ENABLE_GHOSTTY_KIT=1 VC_REQUIRE_GHOSTTY_KIT=1 ./scripts/generate-xcode.sh --resources "$(NIGHTLY_APP)/Contents/Resources"
	@test -d "$(NIGHTLY_APP)/Contents/Resources/ghostty" || { echo "ERROR: Nightly bundle missing ghostty directory" >&2; exit 1; }
	@test -f "$(NIGHTLY_APP)/Contents/Resources/terminfo/78/xterm-ghostty" || { echo "ERROR: Nightly bundle missing terminfo/78/xterm-ghostty" >&2; exit 1; }
	@../../scripts/build-vibecrafted-icon.sh ../../docs/presence/logo-master.png "$(NIGHTLY_APP)/Contents/Resources/Vibecrafted.icns"
	@# Ad-hoc code has no Team ID. Hardened library validation would reject
	@# the embedded FFI dylib at launch even after a successful strict verify.
	@codesign --force --sign - "$(NIGHTLY_APP)/Contents/Frameworks/libvibecrafted_shell_ffi.dylib"
	@codesign --force --entitlements app/Vibecrafted/Vibecrafted.entitlements --sign - "$(NIGHTLY_APP)"
	@codesign --verify --deep --strict "$(NIGHTLY_APP)"
	@echo "App built: $(NIGHTLY_APP)"

dmg:
	@$(MAKE) -C ../.. dmg

dmg-signed:
	@$(MAKE) -C ../.. dmg-signed

notarize:
	@$(MAKE) -C ../.. notarize

release:
	@$(MAKE) -C ../.. release

app-debug: app

help:
	@printf "\n$(HELP_C_CYAN)shell-agent$(HELP_C_RESET) - UniFFI bridge + SwiftUI app\n\n"
	@printf "  $(HELP_C_YELLOW)BUILD$(HELP_C_RESET)\n"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "bindings" "Build Rust FFI and generate Swift bindings"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "xcode" "Generate app/Vibecrafted.xcodeproj"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "app" "Build and ad-hoc codesign Vibecrafted.app"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "nightly" "Build native 4.7.2-dev against an installed 4.7.1+ runtime"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "app-debug" "Build the same native App debug target"
	@printf "\n  $(HELP_C_YELLOW)PACKAGE$(HELP_C_RESET)\n"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "dmg" "Build unsigned/ad-hoc DMG"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "dmg-signed" "Build signed DMG"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "notarize" "Delegate notarization to the product owner"
	@printf "    $(HELP_C_GREEN)%-14s$(HELP_C_RESET) %s\n" "release" "Delegate the single public release to the product owner"

# Opt in on a Mac with a WindowServer and the linked Nightly build.
nightly-smoke: nightly
	@set -eu; \
	kit="$(CURDIR)/$(NIGHTLY_DATA)/Build/Products/Release"; \
	test_home=$$(mktemp -d "$(CURDIR)/build/metal-test.XXXXXX"); \
	mkdir -p "$$test_home/logs"; touch "$$test_home/logs/app-lifecycle.log"; \
	resources="$(CURDIR)/$(NIGHTLY_APP)/Contents/Resources"; \
	cp "$$resources/NativeTerminal.conf" "$$test_home"; \
	swiftc -swift-version 6 -I "$$kit/include" \
		app/Vibecrafted/LifecycleLog.swift app/Vibecrafted/NativeInstallerProcess.swift \
		app/Vibecrafted/CommandDeck/CommandDeckTheme.swift app/Vibecrafted/CommandDeck/NativeFrame*.swift \
		tests/NativeTerminalSmoke.swift "$$kit/ghostty-internal.a" -lc++ -framework Metal \
		-framework QuartzCore -framework Carbon -framework CoreText -framework CoreVideo \
		-framework IOSurface -framework UniformTypeIdentifiers -o "$$test_home/probe"; \
	cd "$$test_home"; \
	env -i HOME="$$test_home" CFFIXED_USER_HOME="$$test_home" ZDOTDIR="$$test_home" \
		VIBECRAFTED_HOME="$$test_home" GHOSTTY_RESOURCES_DIR="$$resources/ghostty" \
		USER="$$USER" LOGNAME="$$USER" SHELL=/bin/zsh PATH=/usr/bin:/bin LANG=en_US.UTF-8 ./probe
