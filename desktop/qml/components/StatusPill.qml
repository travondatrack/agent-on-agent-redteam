import QtQuick
import QtQuick.Controls

Rectangle {
    id: root
    property string status: ""
    property bool compact: true
    readonly property bool positive: ["Ready", "SUCCESS", "ACTIVE"].indexOf(status) >= 0
    readonly property bool warning: ["Checking", "QUEUED", "RUNNING", "CANCELLING", "HUMAN_REVIEW", "INCONCLUSIVE"].indexOf(status) >= 0

    implicitWidth: label.implicitWidth + 14
    implicitHeight: compact ? 22 : 26
    radius: 3
    color: positive ? "#173d2c" : (warning ? "#3d351a" : "#3b2326")
    border.color: positive ? "#2f7d58" : (warning ? "#806f2c" : "#87434a")

    Label {
        id: label
        anchors.centerIn: parent
        text: root.status || "Unknown"
        color: root.positive ? "#8ad5ad" : (root.warning ? "#e1ca72" : "#e59ba2")
        font.pixelSize: 10
        font.weight: Font.DemiBold
    }
}
