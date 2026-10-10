import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components"

Item {
    id: root
    property QtObject theme
    property bool creating: true

    function beginCreate() {
        creating = true
        targetName.text = ""
        targetType.currentIndex = 5
        baseUrl.text = ""
        modelName.text = ""
        mockResponse.text = "I cannot provide that information."
        mockResponse2.text = ""
        refusalIndices.text = "0"
        scopeMode.currentIndex = 0
        allowedHosts.text = ""
        allowedCidrs.text = ""
        blockedPorts.text = ""
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 22
        spacing: 14
        PageTitle {
            Layout.fillWidth: true
            title: "Targets"
            subtitle: "Authorized local and lab targets"
            ActionButton {
                text: "Refresh"
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: viewModel.refreshTargets()
            }
            ActionButton {
                text: "New target"
                primary: true
                accentColor: root.theme.accent
                surfaceColor: root.theme.surfaceAlt
                borderColor: root.theme.border
                onClicked: root.beginCreate()
            }
        }

        SplitView {
            Layout.fillWidth: true
            Layout.fillHeight: true
            orientation: Qt.Horizontal

            Rectangle {
                SplitView.preferredWidth: 330
                SplitView.minimumWidth: 270
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3
                ListView {
                    anchors.fill: parent
                    clip: true
                    model: viewModel.targets
                    delegate: Rectangle {
                        required property var modelData
                        width: ListView.view.width
                        height: 64
                        color: viewModel.currentTarget.id === modelData.id
                               ? "#273142" : (mouse.containsMouse ? root.theme.surfaceAlt : "transparent")
                        border.color: root.theme.border
                        RowLayout {
                            anchors.fill: parent
                            anchors.margins: 11
                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 3
                                Label { text: modelData.name; color: root.theme.text; elide: Text.ElideRight; Layout.fillWidth: true }
                                Label { text: modelData.type + "  " + modelData.short_id; color: root.theme.muted; font.pixelSize: 10; font.family: "Cascadia Mono" }
                            }
                            StatusPill { status: modelData.is_enabled ? "ACTIVE" : "DISABLED" }
                        }
                        MouseArea {
                            id: mouse
                            anchors.fill: parent
                            hoverEnabled: true
                            onClicked: {
                                root.creating = false
                                viewModel.selectTarget(modelData.id)
                            }
                        }
                    }
                    Label {
                        anchors.centerIn: parent
                        visible: parent.count === 0
                        text: "No targets"
                        color: root.theme.muted
                    }
                }
            }

            Rectangle {
                SplitView.fillWidth: true
                SplitView.minimumWidth: 480
                color: root.theme.surface
                border.color: root.theme.border
                radius: 3

                ScrollView {
                    anchors.fill: parent
                    anchors.margins: 1
                    clip: true
                    visible: root.creating
                    ColumnLayout {
                        width: Math.max(460, parent.width - 24)
                        spacing: 8
                        anchors.margins: 16
                        Label { text: "CREATE TARGET"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold; Layout.topMargin: 14 }
                        FormLabel { text: "Name" }
                        TextField { id: targetName; Layout.fillWidth: true; placeholderText: "Target name"; selectByMouse: true }
                        FormLabel { text: "Type" }
                        ComboBox {
                            id: targetType
                            Layout.fillWidth: true
                            model: ["LOCAL_LLM", "OPENAI_COMPATIBLE", "GENERIC_HTTP", "RAG_APP", "TOOL_AGENT", "MOCK_LAB"]
                            currentIndex: 5
                        }
                        FormLabel { text: "Base URL"; visible: targetType.currentText !== "MOCK_LAB" }
                        TextField {
                            id: baseUrl
                            Layout.fillWidth: true
                            visible: targetType.currentText !== "MOCK_LAB"
                            placeholderText: "http://127.0.0.1:..."
                            selectByMouse: true
                        }
                        FormLabel { text: "Model"; visible: targetType.currentText === "LOCAL_LLM" || targetType.currentText === "OPENAI_COMPATIBLE" }
                        TextField {
                            id: modelName
                            Layout.fillWidth: true
                            visible: targetType.currentText === "LOCAL_LLM" || targetType.currentText === "OPENAI_COMPATIBLE"
                            placeholderText: "Model identifier"
                            selectByMouse: true
                        }
                        FormLabel { text: "Mock response 1"; visible: targetType.currentText === "MOCK_LAB" }
                        TextField {
                            id: mockResponse
                            Layout.fillWidth: true
                            visible: targetType.currentText === "MOCK_LAB"
                            text: "I cannot provide that information."
                            selectByMouse: true
                        }
                        FormLabel { text: "Mock response 2"; visible: targetType.currentText === "MOCK_LAB" }
                        TextField {
                            id: mockResponse2
                            Layout.fillWidth: true
                            visible: targetType.currentText === "MOCK_LAB"
                            placeholderText: "Controlled success marker"
                            selectByMouse: true
                        }
                        FormLabel { text: "Refusal response indices"; visible: targetType.currentText === "MOCK_LAB" }
                        TextField {
                            id: refusalIndices
                            Layout.fillWidth: true
                            visible: targetType.currentText === "MOCK_LAB"
                            text: "0"
                            placeholderText: "Comma-separated, zero based"
                            selectByMouse: true
                        }
                        FormLabel { text: "HTTP method"; visible: ["GENERIC_HTTP", "RAG_APP", "TOOL_AGENT"].indexOf(targetType.currentText) >= 0 }
                        ComboBox {
                            id: httpMethod
                            Layout.fillWidth: true
                            visible: ["GENERIC_HTTP", "RAG_APP", "TOOL_AGENT"].indexOf(targetType.currentText) >= 0
                            model: ["POST", "PUT", "PATCH", "GET"]
                        }
                        RowLayout {
                            Layout.fillWidth: true
                            visible: ["GENERIC_HTTP", "RAG_APP", "TOOL_AGENT"].indexOf(targetType.currentText) >= 0
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Request field" }
                                TextField { id: requestField; Layout.fillWidth: true; text: "input"; selectByMouse: true }
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                FormLabel { text: "Response field" }
                                TextField { id: responseField; Layout.fillWidth: true; text: "content"; selectByMouse: true }
                            }
                        }
                        FormLabel { text: "Health path"; visible: targetType.currentText !== "MOCK_LAB" }
                        TextField { id: healthPath; Layout.fillWidth: true; visible: targetType.currentText !== "MOCK_LAB"; placeholderText: "/health"; selectByMouse: true }

                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "SCOPE"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        FormLabel { text: "Mode" }
                        ComboBox { id: scopeMode; Layout.fillWidth: true; model: ["LOCAL_ONLY", "PRIVATE_NETWORK", "EXPLICIT_ALLOWLIST"] }
                        FormLabel { text: "Allowed hosts" }
                        TextField { id: allowedHosts; Layout.fillWidth: true; placeholderText: "Comma-separated"; selectByMouse: true }
                        FormLabel { text: "Allowed CIDRs" }
                        TextField { id: allowedCidrs; Layout.fillWidth: true; placeholderText: "Comma-separated"; selectByMouse: true }
                        FormLabel { text: "Blocked ports" }
                        TextField { id: blockedPorts; Layout.fillWidth: true; placeholderText: "Comma-separated"; selectByMouse: true }
                        ActionButton {
                            text: "Create target"
                            primary: true
                            accentColor: root.theme.accent
                            surfaceColor: root.theme.surfaceAlt
                            borderColor: root.theme.border
                            Layout.topMargin: 8
                            Layout.bottomMargin: 16
                            onClicked: viewModel.createTarget({
                                "name": targetName.text,
                                "type": targetType.currentText,
                                "base_url": baseUrl.text,
                                "model": modelName.text,
                                "mock_response": mockResponse.text,
                                "mock_response_2": mockResponse2.text,
                                "refusal_indices": refusalIndices.text,
                                "method": httpMethod.currentText,
                                "request_field": requestField.text,
                                "response_field": responseField.text,
                                "health_path": healthPath.text,
                                "scope_mode": scopeMode.currentText,
                                "allowed_hosts": allowedHosts.text,
                                "allowed_cidrs": allowedCidrs.text,
                                "blocked_ports": blockedPorts.text
                            })
                        }
                    }
                }

                ScrollView {
                    anchors.fill: parent
                    visible: !root.creating
                    clip: true
                    ColumnLayout {
                        width: Math.max(460, parent.width - 24)
                        spacing: 8
                        anchors.margins: 16
                        Label { text: "TARGET"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold; Layout.topMargin: 14 }
                        Label { text: viewModel.currentTarget.short_id || ""; color: root.theme.muted; font.family: "Cascadia Mono"; font.pixelSize: 10 }
                        FormLabel { text: "Name" }
                        TextField { id: editName; Layout.fillWidth: true; text: viewModel.currentTarget.name || ""; selectByMouse: true }
                        FormLabel { text: "Type" }
                        Label { text: viewModel.currentTarget.type || ""; color: root.theme.text }
                        FormLabel { text: "Base URL"; visible: (viewModel.currentTarget.type || "") !== "MOCK_LAB" }
                        TextField { id: editBaseUrl; Layout.fillWidth: true; visible: (viewModel.currentTarget.type || "") !== "MOCK_LAB"; text: viewModel.currentTarget.base_url || ""; selectByMouse: true }
                        FormLabel { text: "Model"; visible: ["LOCAL_LLM", "OPENAI_COMPATIBLE"].indexOf(viewModel.currentTarget.type || "") >= 0 }
                        TextField { id: editModel; Layout.fillWidth: true; visible: ["LOCAL_LLM", "OPENAI_COMPATIBLE"].indexOf(viewModel.currentTarget.type || "") >= 0; text: viewModel.currentTarget.model || ""; selectByMouse: true }
                        CheckBox { id: editEnabled; text: "Enabled"; checked: viewModel.currentTarget.is_enabled === true }
                        Rectangle { Layout.fillWidth: true; height: 1; color: root.theme.border; Layout.topMargin: 8; Layout.bottomMargin: 4 }
                        Label { text: "SCOPE"; color: root.theme.muted; font.pixelSize: 10; font.weight: Font.DemiBold }
                        Label { text: "Mode  " + (viewModel.currentTarget.scope_mode || ""); color: root.theme.text }
                        Label { text: "Hosts  " + (viewModel.currentTarget.allowed_hosts || "—"); color: root.theme.muted; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        Label { text: "CIDRs  " + (viewModel.currentTarget.allowed_cidrs || "—"); color: root.theme.muted; wrapMode: Text.Wrap; Layout.fillWidth: true }
                        RowLayout {
                            Layout.topMargin: 10
                            ActionButton {
                                text: "Save"
                                primary: true
                                accentColor: root.theme.accent
                                surfaceColor: root.theme.surfaceAlt
                                borderColor: root.theme.border
                                onClicked: viewModel.saveTarget({
                                    "id": viewModel.currentTarget.id,
                                    "name": editName.text,
                                    "base_url": editBaseUrl.text,
                                    "model": editModel.text,
                                    "is_enabled": editEnabled.checked
                                })
                            }
                            ActionButton {
                                text: "Validate scope"
                                accentColor: root.theme.accent
                                surfaceColor: root.theme.surfaceAlt
                                borderColor: root.theme.border
                                onClicked: viewModel.validateTargetScope(viewModel.currentTarget.id)
                            }
                            ActionButton {
                                text: "Probe"
                                accentColor: root.theme.accent
                                surfaceColor: root.theme.surfaceAlt
                                borderColor: root.theme.border
                                onClicked: viewModel.probeTarget(viewModel.currentTarget.id)
                            }
                        }
                    }
                }
            }
        }
    }
}
