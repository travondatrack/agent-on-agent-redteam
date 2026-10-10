import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

RowLayout {
    id: root
    property string title: ""
    property string subtitle: ""
    default property alias actions: actionRow.data

    spacing: 12
    ColumnLayout {
        Layout.fillWidth: true
        spacing: 2
        Label {
            text: root.title
            color: "#f0f1f2"
            font.pixelSize: 20
            font.weight: Font.DemiBold
        }
        Label {
            visible: root.subtitle.length > 0
            text: root.subtitle
            color: "#8f949c"
            font.pixelSize: 11
        }
    }
    RowLayout {
        id: actionRow
        spacing: 8
    }
}
