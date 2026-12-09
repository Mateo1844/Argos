import QtQuick
import qs.Common
import qs.DCommon.Widgets
import qs.Modules.Plugins

PluginSettings {
    id: root
    pluginId: "duxAi"

    readonly property bool onWindows: root.hostPlatform === "windows"

    StyledText {
        width: parent.width
        text: "Argos"
        font.pixelSize: Theme.fontSizeLarge + 4
        font.weight: Font.Bold
        color: Theme.onSurface
    }

    StyledText {
        width: parent.width
        wrapMode: Text.WordWrap
        text: "Uses the Claude Code CLI with your Claude subscription. Run `claude` once in a terminal and /login before first use."
        font.pixelSize: Theme.fontSizeSmall
        color: Theme.onSurfaceVariant
    }

    SettingsSection {
        title: "Chat"
        icon: "chat"

        SelectionSetting {
            settingKey: "model"
            label: "Default model"
            description: "Also changeable in the chat window. Haiku is cheapest, Opus is strongest."
            options: [
                { label: "Sonnet", value: "sonnet" },
                { label: "Opus", value: "opus" },
                { label: "Haiku", value: "haiku" }
            ]
            defaultValue: "sonnet"
        }

        SelectionSetting {
            settingKey: "effort"
            label: "Default thinking level"
            description: "Higher = better answers on hard questions, but slower and uses more of your usage limit."
            options: [
                { label: "Low", value: "low" },
                { label: "Medium", value: "medium" },
                { label: "High", value: "high" },
                { label: "Extra high", value: "xhigh" },
                { label: "Max", value: "max" }
            ]
            defaultValue: "medium"
        }

        StringSetting {
            settingKey: "models"
            label: "Models in the picker"
            description: "Comma-separated Claude Code model names or aliases."
            placeholder: "sonnet,opus,haiku"
            defaultValue: "sonnet,opus,haiku"
        }

        StringSetting {
            settingKey: "extraInstructions"
            label: "Extra instructions"
            description: "Added to the system prompt, e.g. \"Answer in Dutch\"."
            placeholder: "Optional"
            defaultValue: ""
        }
    }

    SettingsSection {
        title: "What Claude can see"
        icon: "visibility"

        ToggleSetting {
            settingKey: "includeWindow"
            label: "Include active window"
            description: root.onWindows
                ? "Quietly tells Claude which app and window title you were looking at (about 20 tokens), so \"this folder\" or \"this file\" works."
                : "Quietly tells Claude which app and window title you were looking at (about 20 tokens), so \"this folder\" or \"this file\" works. Tip: in Dolphin turn on Configure → Interface → \"Show the full path inside the title bar\"."
            defaultValue: true
        }

        ToggleSetting {
            settingKey: "screenViewer"
            label: "Screen viewer"
            description: "Claude may take a screenshot of your active window when you ask about something on screen that you didn't select. Also in the chat's quick settings (gear)."
            defaultValue: true
        }

        SelectionSetting {
            settingKey: "maxImageSide"
            label: "Screenshot size limit"
            description: root.onWindows
                ? "Big selections are shrunk before sending. Smaller = fewer tokens."
                : "Big selections are shrunk before sending (needs python3-pillow). Smaller = fewer tokens."
            options: [
                { label: "800 px", value: "800" },
                { label: "1280 px (recommended)", value: "1280" },
                { label: "1568 px (max detail)", value: "1568" },
                { label: "Don't shrink", value: "0" }
            ]
            defaultValue: "1280"
        }

        ToggleSetting {
            settingKey: "allowWeb"
            label: "Allow web search"
            description: "Lets Claude search the web. Off by default because tool definitions cost extra tokens."
            defaultValue: false
        }
    }

    SettingsSection {
        title: "Agent mode"
        icon: "smart_toy"
        subtitle: "With the Agent button on, Claude can read files and run commands on your PC, using your normal Claude Code setup (settings, MCP servers). Changes wait for your Allow/Deny. sudo, rm -rf, ~/.ssh and ~/.gnupg are always blocked. Uses more tokens than normal chat."

        ToggleSetting {
            settingKey: "agentDefault"
            label: "Start in agent mode"
            description: "Agent button turned on when Argos starts."
            defaultValue: false
        }

        SelectionSetting {
            settingKey: "permLevel"
            label: "Permission level"
            description: "What Claude may do without asking."
            options: [
                { label: "Ask for everything (even reading)", value: "ask_all" },
                { label: "Ask for changes (recommended)", value: "ask_changes" },
                { label: "Trusted folders: free edits there", value: "trusted" }
            ]
            defaultValue: "ask_changes"
        }

        StringSetting {
            settingKey: "trustedFolders"
            label: "Trusted folders"
            description: "Only with \"Trusted folders\": Claude may edit files here without asking. Comma-separated."
            placeholder: "~/Projects, ~/Documents/Thesis"
            defaultValue: ""
        }

        StringSetting {
            settingKey: "askFolders"
            label: "Always ask for these folders"
            description: "Edits here always need your OK, whatever the level. Comma-separated."
            placeholder: "~/Documents/KUL"
            defaultValue: ""
        }

        StringSetting {
            settingKey: "denyFolders"
            label: "Never touch these folders"
            description: "Claude can't read or edit these at all. Comma-separated."
            placeholder: "~/Private"
            defaultValue: ""
        }
    }

    SettingsSection {
        title: "Lecture mode"
        icon: "school"
        subtitle: "Argos listens to the lecture and turns it into text on this PC: no audio is saved or uploaded, only the text of the last 15 min, forgotten when you turn it off. "
                  + (root.onWindows ? "Turn it on in the gear or tray menu; then Win+Shift+Z (or the lecture button in the chat) asks about the last minutes. One-time install: windows\\install.ps1 -Lecture"
                                    : "Turn it on in the gear menu; then the shortcut below (or the lecture button in the chat) asks about the last minutes. One-time install: ./install.sh --lecture")

        SelectionSetting {
            settingKey: "lectureMinutes"
            label: "How far back"
            description: "How many minutes of the lecture go with a question. Also changeable in the chat, per question. 2 minutes is about 400 tokens."
            options: [
                { label: "1 minute", value: "1" },
                { label: "2 minutes", value: "2" },
                { label: "3 minutes", value: "3" },
                { label: "5 minutes", value: "5" },
                { label: "10 minutes", value: "10" }
            ]
            defaultValue: "2"
        }

        SelectionSetting {
            settingKey: "lectureSource"
            label: "Listen to"
            description: "System sound: a lecture playing on this PC (recording, livestream, Teams). Microphone: a lecture in the room. Applies the next time you turn lecture mode on."
            options: [
                { label: "System sound", value: "system" },
                { label: "Microphone", value: "mic" }
            ]
            defaultValue: "system"
        }

        ToggleSetting {
            settingKey: "lectureScreenshot"
            label: "Add a screenshot"
            description: "Sends a screenshot of your screen (the slides) with the question: the monitor picked for the screen viewer, else the one you're on."
            defaultValue: true
        }

        SelectionSetting {
            settingKey: "lectureModel"
            label: "Speech recognition model"
            description: "Bigger = fewer wrong words but more CPU. Downloaded once, the first time you use it."
            options: [
                { label: "Base (fast, 150 MB)", value: "base" },
                { label: "Small (recommended, 500 MB)", value: "small" },
                { label: "Medium (best, slow without GPU, 1.5 GB)", value: "medium" }
            ]
            defaultValue: "small"
        }

        SelectionSetting {
            settingKey: "lectureLanguage"
            label: "Lecture language"
            description: "Fixing the language avoids mistakes when it's mixed with English terms."
            options: [
                { label: "Detect automatically", value: "auto" },
                { label: "Dutch", value: "nl" },
                { label: "English", value: "en" },
                { label: "French", value: "fr" },
                { label: "German", value: "de" }
            ]
            defaultValue: "auto"
        }
    }

    SettingsSection {
        title: "Appearance"
        icon: "auto_awesome"

        ToggleSetting {
            settingKey: "floatingBubble"
            label: "Floating bubble"
            description: "A small round button that floats above everything, also fullscreen video (handy during lectures). Drag it anywhere; click opens the chat, right-click asks about a screen region."
            defaultValue: false
        }

        SelectionSetting {
            settingKey: "pillColor"
            label: root.onWindows ? "Tray icon background" : "Bar icon background"
            options: [
                { label: "Claude orange", value: "claude" },
                { label: "Theme accent", value: "theme" },
                { label: "Transparent (logo only)", value: "transparent" }
            ]
            defaultValue: "claude"
        }

        ToggleSetting {
            settingKey: "showBorder"
            label: "Window border"
            description: "Thin outline around the chat window so you can see where it ends."
            defaultValue: true
        }

        ToggleSetting {
            settingKey: "showUsage"
            label: "Show token and session usage"
            description: "Small counter in the chat: tokens used in this chat, and how much of your 5-hour session limit you've used (e.g. \"128 tok · 24%\")."
            defaultValue: true
        }
    }

    // Windows has its own shortcut settings (see windows/qml/SettingsWindow.qml).
    SettingsSection {
        visible: !root.onWindows
        title: "Keyboard shortcuts"
        icon: "start"
        subtitle: "For niri: add these to ~/.config/niri/config.kdl inside binds { }."

        StyledText {
            width: parent.width
            wrapMode: Text.WrapAnywhere
            text: "Mod+Shift+A { spawn \"dms\" \"ipc\" \"call\" \"widget\" \"openWith\" \"duxAi\" \"capture\"; }\nMod+Shift+X { spawn \"dms\" \"ipc\" \"call\" \"widget\" \"openWith\" \"duxAi\" \"text\"; }\nMod+Shift+Z { spawn \"dms\" \"ipc\" \"call\" \"widget\" \"openWith\" \"duxAi\" \"lecture\"; }"
            font.family: "monospace"
            font.pixelSize: Theme.fontSizeSmall
            color: Theme.onSurface
        }
    }
}
