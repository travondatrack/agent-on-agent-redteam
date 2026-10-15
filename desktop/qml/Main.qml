import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "components"
import "pages"

ApplicationWindow {
    id: window
    width: viewModel.initialWindowWidth
    height: viewModel.initialWindowHeight
    minimumWidth: 960
    minimumHeight: 640
    visible: true
    title: "Agent Red Team"
    color: theme.background

    palette.window: theme.background
    palette.windowText: theme.text
    palette.base: theme.surface
    palette.alternateBase: theme.surfaceAlt
    palette.text: theme.text
    palette.button: theme.surfaceAlt
    palette.buttonText: theme.text
    palette.highlight: theme.accent
    palette.highlightedText: "#ffffff"

    onClosing: viewModel.saveWindowSize(width, height)

    QtObject {
        id: theme
        readonly property color background: "#17191c"
        readonly property color sidebar: "#1d1f23"
        readonly property color surface: "#212429"
        readonly property color surfaceAlt: "#282c31"
        readonly property color border: "#343941"
        readonly property color text: "#e6e8eb"
        readonly property color muted: "#9298a1"
        readonly property color accent: "#4f8cff"
        readonly property color danger: "#d56a73"
    }

    header: Rectangle {
        height: 44
        color: theme.surface
        border.color: theme.border
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 12
            spacing: 10
            Label {
                text: "AGENT RED TEAM"
                color: theme.text
                font.pixelSize: 12
                font.weight: Font.DemiBold
                Layout.preferredWidth: 162
            }
            Item { Layout.fillWidth: true }
            Label { text: "API"; color: theme.muted; font.pixelSize: 10 }
            TextField {
                id: apiUrlField
                text: viewModel.apiBaseUrl
                Layout.preferredWidth: 240
                implicitHeight: 28
                font.family: "Cascadia Mono"
                font.pixelSize: 10
                selectByMouse: true
                onAccepted: viewModel.setApiBaseUrl(text)
            }
            ActionButton {
                text: "Apply"
                accentColor: theme.accent
                surfaceColor: theme.surfaceAlt
                borderColor: theme.border
                onClicked: viewModel.setApiBaseUrl(apiUrlField.text)
            }
            TextField {
                id: apiTokenField
                objectName: "apiTokenField"
                Layout.preferredWidth: 140
                implicitHeight: 28
                placeholderText: "API token"
                echoMode: TextInput.Password
                selectByMouse: true
                onAccepted: {
                    viewModel.setApiAuthToken(text)
                    clear()
                }
            }
            ActionButton {
                text: "Authenticate"
                objectName: "apiAuthenticateButton"
                accentColor: theme.accent
                surfaceColor: theme.surfaceAlt
                borderColor: theme.border
                onClicked: {
                    viewModel.setApiAuthToken(apiTokenField.text)
                    apiTokenField.clear()
                }
            }
            BusyIndicator {
                running: viewModel.busy
                visible: running
                implicitWidth: 22
                implicitHeight: 22
            }
        }
    }

    RowLayout {
        anchors.fill: parent
        spacing: 0

        Rectangle {
            Layout.preferredWidth: 178
            Layout.fillHeight: true
            color: theme.sidebar
            border.color: theme.border
            ColumnLayout {
                anchors.fill: parent
                anchors.margins: 9
                spacing: 4
                NavButton {
                    Layout.fillWidth: true
                    text: "Dashboard"
                    selected: viewModel.currentPage === "dashboard"
                    accentColor: theme.accent
                    onClicked: viewModel.navigate("dashboard")
                }
                NavButton {
                    Layout.fillWidth: true
                    text: "Targets"
                    selected: viewModel.currentPage === "targets"
                    accentColor: theme.accent
                    onClicked: viewModel.navigate("targets")
                }
                NavButton {
                    Layout.fillWidth: true
                    text: "Campaigns"
                    selected: viewModel.currentPage === "campaigns"
                    accentColor: theme.accent
                    onClicked: viewModel.navigate("campaigns")
                }
                NavButton {
                    objectName: "evaluationNavigation"
                    Layout.fillWidth: true
                    text: "Judge & Evaluation"
                    selected: viewModel.currentPage === "evaluation"
                    accentColor: theme.accent
                    onClicked: viewModel.navigate("evaluation")
                }
                NavButton {
                    Layout.fillWidth: true
                    text: "Runs"
                    selected: viewModel.currentPage === "runs" || viewModel.currentPage === "run_detail"
                    accentColor: theme.accent
                    onClicked: viewModel.navigate("runs")
                }
                Item { Layout.fillHeight: true }
                Label {
                    Layout.fillWidth: true
                    text: "Local operation only"
                    color: theme.muted
                    font.pixelSize: 10
                    wrapMode: Text.Wrap
                }
            }
        }

        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: viewModel.currentPage === "dashboard" ? 0
                          : viewModel.currentPage === "targets" ? 1
                          : viewModel.currentPage === "campaigns" ? 2
                          : viewModel.currentPage === "runs" ? 3
                          : viewModel.currentPage === "evaluation" ? 5 : 4
            DashboardPage { theme: theme }
            TargetsPage { theme: theme }
            CampaignsPage { theme: theme }
            RunsPage { theme: theme }
            RunDetailPage { theme: theme }
            EvaluationPage { theme: theme }
        }
    }

    Rectangle {
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.margins: 18
        width: Math.min(440, messageRow.implicitWidth + 24)
        height: 38
        visible: viewModel.message.length > 0
        radius: 3
        color: viewModel.messageKind === "error" ? "#3b2326" : "#20362d"
        border.color: viewModel.messageKind === "error" ? "#87434a" : "#2f7d58"
        z: 20
        RowLayout {
            id: messageRow
            anchors.fill: parent
            anchors.leftMargin: 12
            anchors.rightMargin: 6
            Label {
                Layout.fillWidth: true
                text: viewModel.message
                color: theme.text
                elide: Text.ElideRight
            }
            ToolButton {
                text: "×"
                onClicked: viewModel.clearMessage()
            }
        }
    }
}
