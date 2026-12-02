import Foundation

struct Point {
    let y: Int
    let x: Int
}

final class Node {
    let label: String
    var next: Node?
    init(label: String) {
        self.label = label
    }
}

struct OrderError: Error {
    let message: String
}

@main
struct ConformanceDriver {
    static func main() throws {
        let args = CommandLine.arguments
        let contractPath = args[1]
        let inputsPath = args[2]
        let outPath = args[3]
        let isolatedFrom: String? = (args.count >= 6 && args[4] == "--isolated-from") ? args[5] : nil

        let rec = CheckpointRecorder.shared
        _ = try rec.setContract(contractPath)
        _ = try rec.setInputs(inputsPath)
        if let iso = isolatedFrom {
            _ = try rec.setIsolatedFrom(iso)
        }
        try rec.setOutput(outPath)

        let isIso = isolatedFrom != nil
        let text = try String(contentsOfFile: inputsPath, encoding: .utf8)
        for line in text.split(separator: "\n", omittingEmptySubsequences: true) {
            let data = Data(line.utf8)
            let row = try JSONSerialization.jsonObject(with: data) as! [String: Any]
            let id = row["id"] as! String
            let caseName = row["case"] as! String
            rec.begin(id)
            if caseName == "all" {
                rec.checkpoint("primitives", [
                    "zero": 0,
                    "int": -42,
                    "float": 3.5,
                    "bool_t": true,
                    "bool_f": false,
                    "null": Optional<String>.none as Any,
                    "str": "café \"😀\"\n\t\\",
                    "nan": Double.nan,
                    "inf": Double.infinity,
                    "ninf": -Double.infinity,
                    "sci_small": 1e-7,
                    "sci_huge": 1.5e300,
                    "sci_e21": 1e21,
                    "f_1e_5": 1e-5,
                    "f_0001": 0.0001,
                    "f_1_5e_10": 1.5e-10,
                    "f_subnorm": 5e-324,
                    "f_max": 1.7976931348623157e308,
                    "f_neg0": -0.0,
                    "bytes": Data([0x00, 0x0F, 0xDE, 0xAD, 0xBE, 0xEF]),
                ] as [String: Any], isolated: isIso ? false : nil, isolatedReason: isIso ? "no earlier checkpoint" : nil)
                rec.checkpoint("ordering", [
                    "uni": ["\u{1F600}": 1, "\u{FFFD}": 2],
                    "str_set": Set(["\u{1F600}", "\u{FFFD}"]),
                    "int_set": Set([3, 1, 2]),
                    "float_set": Set([1e-5, 0.01, 0.0001, 1.5e-10, 5e-324, 1.7976931348623157e308]),
                    "obj": Point(y: 2, x: 1),
                ] as [String: Any])
                let node = Node(label: "root")
                node.next = node
                rec.checkpoint("limits", [
                    "dict": ["a": ["b": ["c": 1]]],
                    "arr": ["a": ["b": [1]]],
                    "set": ["a": ["b": Set([1])]],
                    "cycle": node,
                ] as [String: Any])
                rec.checkpoint("ignored", [
                    "trace": 99,
                    "keep": 1,
                    "items": [["tmp": 1, "v": 2]],
                    "nested": ["secret": "x", "ok": 2],
                ] as [String: Any])
                rec.checkpoint("step", 10)
                rec.checkpoint("mid", ["k": "v"], isolated: isIso ? true : nil)
                rec.checkpoint("step", 20)
                rec.checkpoint("flag", true)
                rec.checkpoint("label", "hi")
                rec.checkpoint("items_list", [1, 2, 3])
                rec.checkpoint("empty_list", [] as [Int])
                rec.checkpoint("empty_dict", [:] as [String: Int])
                rec.checkpoint("nil_val", nil)
                rec.checkpoint("sci_val", 1e-7)
                rec.checkpoint("big_int", 1 << 60)
                rec.checkpoint("parse#1", 7)
                if isolatedFrom == nil { rec.confirmEntry(true) }
            } else if caseName == "err_msg" {
                rec.checkpoint("err", nil, error: errorText(OrderError(message: "  bad input  ")))
                if isolatedFrom == nil { rec.confirmEntry(true) }
            } else if caseName == "err_empty" {
                rec.checkpoint("err", nil, error: errorText(OrderError(message: "")))
                if isolatedFrom == nil { rec.confirmEntry(true) }
            }
            _ = try rec.end()
        }
        try rec.finish()
    }
}
