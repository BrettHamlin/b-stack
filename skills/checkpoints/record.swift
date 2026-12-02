import CryptoKit
import Foundation

/// Canonical JSON value matching skills/checkpoints/FORMAT.md.
public enum JSONValue: Equatable {
    case null
    case bool(Bool)
    case int(Int64)
    case uint(UInt64)
    case double(Double)
    case string(String)
    case array([JSONValue])
    case object([String: JSONValue])
}

@inline(__always)
public func compareCodePoints(_ a: String, _ b: String) -> Bool {
    return a.unicodeScalars.lexicographicallyPrecedes(b.unicodeScalars)
}

private func escapeJSONString(_ s: String) -> String {
    var out = "\""
    out.reserveCapacity(s.utf8.count + 2)
    for scalar in s.unicodeScalars {
        switch scalar.value {
        case 0x22: out += "\\\""
        case 0x5C: out += "\\\\"
        case 0x08: out += "\\b"
        case 0x0C: out += "\\f"
        case 0x0A: out += "\\n"
        case 0x0D: out += "\\r"
        case 0x09: out += "\\t"
        case 0x00..<0x20:
            out += String(format: "\\u%04x", scalar.value)
        default:
            out.unicodeScalars.append(scalar)
        }
    }
    out += "\""
    return out
}

public func canonicalJSON(_ value: JSONValue) -> String {
    switch value {
    case .null:
        return "null"
    case .bool(let b):
        return b ? "true" : "false"
    case .int(let i):
        return String(i)
    case .uint(let u):
        return String(u)
    case .double(let d):
        if d.isNaN { return escapeJSONString("nan") }
        if d.isInfinite { return escapeJSONString(d < 0 ? "-inf" : "inf") }
        return String(d)
    case .string(let s):
        return escapeJSONString(s)
    case .array(let items):
        return "[" + items.map { canonicalJSON($0) }.joined(separator: ",") + "]"
    case .object(let dict):
        let keys = dict.keys.sorted(by: compareCodePoints)
        let pairs = keys.map { k in
            "\(escapeJSONString(k)):\(canonicalJSON(dict[k]!))"
        }
        return "{" + pairs.joined(separator: ",") + "}"
    }
}

public func prettyJSON(_ value: JSONValue, indent: Int = 0) -> String {
    let pad = String(repeating: " ", count: indent)
    let innerPad = String(repeating: " ", count: indent + 2)
    switch value {
    case .array(let items):
        if items.isEmpty { return "[]" }
        let body = items.map { "\(innerPad)\(prettyJSON($0, indent: indent + 2))" }.joined(separator: ",\n")
        return "[\n\(body)\n\(pad)]"
    case .object(let dict):
        if dict.isEmpty { return "{}" }
        let keys = dict.keys.sorted(by: compareCodePoints)
        let body = keys.map { k in
            "\(innerPad)\(escapeJSONString(k)): \(prettyJSON(dict[k]!, indent: indent + 2))"
        }.joined(separator: ",\n")
        return "{\n\(body)\n\(pad)}"
    default:
        return canonicalJSON(value)
    }
}

public func sha256Hex(_ data: Data) -> String {
    let digest = SHA256.hash(data: data)
    return digest.map { String(format: "%02x", $0) }.joined()
}

private func jsonValueFromFoundation(_ obj: Any) -> JSONValue {
    if obj is NSNull {
        return .null
    }
    if let b = obj as? Bool {
        return .bool(b)
    }
    if let num = obj as? NSNumber {
        if CFGetTypeID(num) == CFBooleanGetTypeID() {
            return .bool(num.boolValue)
        }
        let objCType = String(cString: num.objCType)
        if objCType == "d" || objCType == "f" {
            let d = num.doubleValue
            if d.isNaN { return .string("nan") }
            if d.isInfinite { return .string(d < 0 ? "-inf" : "inf") }
            return .double(d)
        }
        if objCType == "Q" {
            return .uint(num.uint64Value)
        }
        return .int(num.int64Value)
    }
    if let s = obj as? String {
        return .string(s)
    }
    if let arr = obj as? [Any] {
        return .array(arr.map { jsonValueFromFoundation($0) })
    }
    if let dict = obj as? [String: Any] {
        var out: [String: JSONValue] = [:]
        out.reserveCapacity(dict.count)
        for (k, v) in dict {
            out[k] = jsonValueFromFoundation(v)
        }
        return .object(out)
    }
    return .string(String(describing: obj))
}

public func parseJSONFile(_ path: String) throws -> JSONValue {
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    let obj = try JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed])
    return jsonValueFromFoundation(obj)
}

public func contractSha(_ path: String) throws -> String {
    let parsed = try parseJSONFile(path)
    let canonical = canonicalJSON(parsed)
    return sha256Hex(Data(canonical.utf8))
}

private func unwrapOptional(_ value: Any) -> Any? {
    let mirror = Mirror(reflecting: value)
    if mirror.displayStyle != .optional {
        return value
    }
    guard let first = mirror.children.first else {
        return nil
    }
    return unwrapOptional(first.value)
}

private func shortTypeName(_ value: Any) -> String {
    let raw = String(describing: type(of: value))
    if let lt = raw.firstIndex(of: "<") {
        return String(raw[..<lt])
    }
    return raw
}

private let isoFormatter: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return f
}()

public func serializeCheckpointValue(
    _ rawValue: Any?,
    maxDepth: Int = 6,
    depth: Int = 0,
    seen: Set<ObjectIdentifier> = []
) -> JSONValue {
    guard let nonNil = rawValue, let value = unwrapOptional(nonNil) else {
        return .null
    }
    if let jv = value as? JSONValue {
        return jv
    }
    if value is NSNull {
        return .null
    }
    if let b = value as? Bool {
        return .bool(b)
    }
    if let i = value as? Int { return .int(Int64(i)) }
    if let i = value as? Int8 { return .int(Int64(i)) }
    if let i = value as? Int16 { return .int(Int64(i)) }
    if let i = value as? Int32 { return .int(Int64(i)) }
    if let i = value as? Int64 { return .int(i) }
    if let u = value as? UInt { return .uint(UInt64(u)) }
    if let u = value as? UInt8 { return .uint(UInt64(u)) }
    if let u = value as? UInt16 { return .uint(UInt64(u)) }
    if let u = value as? UInt32 { return .uint(UInt64(u)) }
    if let u = value as? UInt64 { return .uint(u) }
    if let d = value as? Double {
        if d.isNaN { return .string("nan") }
        if d.isInfinite { return .string(d < 0 ? "-inf" : "inf") }
        return .double(d)
    }
    if let f = value as? Float {
        let d = Double(f)
        if d.isNaN { return .string("nan") }
        if d.isInfinite { return .string(d < 0 ? "-inf" : "inf") }
        return .double(d)
    }
    if let num = value as? NSNumber {
        if CFGetTypeID(num) == CFBooleanGetTypeID() {
            return .bool(num.boolValue)
        }
        let objCType = String(cString: num.objCType)
        if objCType == "d" || objCType == "f" {
            let d = num.doubleValue
            if d.isNaN { return .string("nan") }
            if d.isInfinite { return .string(d < 0 ? "-inf" : "inf") }
            return .double(d)
        }
        return .int(num.int64Value)
    }
    if let s = value as? String {
        return .string(s)
    }
    if let data = value as? Data {
        let hex = data.map { String(format: "%02x", $0) }.joined()
        return .object(["__type__": .string("bytes"), "hex": .string(hex)])
    }
    if let date = value as? Date {
        return .object(["__type__": .string("Date"), "iso": .string(isoFormatter.string(from: date))])
    }

    let mirror = Mirror(reflecting: value)
    let isClass = type(of: value) is AnyClass
    var nextSeen = seen
    let normalizedTypeName: String
    switch mirror.displayStyle {
    case .dictionary:
        normalizedTypeName = "dict"
    case .collection, .tuple:
        normalizedTypeName = "list"
    case .set:
        normalizedTypeName = "set"
    default:
        if value is NSDictionary {
            normalizedTypeName = "dict"
        } else if value is NSArray {
            normalizedTypeName = "list"
        } else if value is NSSet {
            normalizedTypeName = "set"
        } else {
            normalizedTypeName = shortTypeName(value)
        }
    }

    if isClass {
        let oid = ObjectIdentifier(value as AnyObject)
        if seen.contains(oid) {
            return .string("<cycle:\(normalizedTypeName)>")
        }
        nextSeen.insert(oid)
    }
    if depth >= maxDepth {
        return .string("<max_depth:\(normalizedTypeName)>")
    }

    let nextDepth = depth + 1

    if mirror.displayStyle == .dictionary {
        var out: [String: JSONValue] = [:]
        for child in mirror.children {
            let pair = Mirror(reflecting: child.value)
            let pairChildren = Array(pair.children)
            if pairChildren.count == 2 {
                let keyStr = String(describing: pairChildren[0].value)
                out[keyStr] = serializeCheckpointValue(pairChildren[1].value, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
            }
        }
        return .object(out)
    }
    if let nsDict = value as? NSDictionary {
        var out: [String: JSONValue] = [:]
        for (k, v) in nsDict {
            out[String(describing: k)] = serializeCheckpointValue(v, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
        }
        return .object(out)
    }
    if mirror.displayStyle == .collection || mirror.displayStyle == .tuple {
        let items = mirror.children.map {
            serializeCheckpointValue($0.value, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
        }
        return .array(items)
    }
    if let nsArr = value as? NSArray {
        let items = nsArr.map {
            serializeCheckpointValue($0, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
        }
        return .array(items)
    }
    if mirror.displayStyle == .set {
        var items = mirror.children.map {
            serializeCheckpointValue($0.value, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
        }
        items.sort { compareCodePoints(canonicalJSON($0), canonicalJSON($1)) }
        return .array(items)
    }
    if let nsSet = value as? NSSet {
        var items = nsSet.allObjects.map {
            serializeCheckpointValue($0, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
        }
        items.sort { compareCodePoints(canonicalJSON($0), canonicalJSON($1)) }
        return .array(items)
    }

    // Struct or class instance
    var out: [String: JSONValue] = ["__type__": .string(shortTypeName(value))]
    var cur: Mirror? = mirror
    while let m = cur {
        for child in m.children {
            if let label = child.label {
                out[label] = serializeCheckpointValue(child.value, maxDepth: maxDepth, depth: nextDepth, seen: nextSeen)
            }
        }
        cur = m.superclassMirror
    }
    return .object(out)
}

private func parseIgnorePath(_ pattern: String) -> [String] {
    var tokens: [String] = []
    for rawPart in pattern.split(separator: ".", omittingEmptySubsequences: true) {
        var rest = String(rawPart)
        while !rest.isEmpty {
            if let range = rest.range(of: "[]") {
                if range.lowerBound > rest.startIndex {
                    tokens.append(String(rest[..<range.lowerBound]))
                }
                tokens.append("[]")
                rest = String(rest[range.upperBound...])
            } else {
                tokens.append(rest)
                break
            }
        }
    }
    return tokens
}

private func dropPath(_ value: JSONValue, _ tokens: ArraySlice<String>) -> JSONValue {
    guard let head = tokens.first else { return value }
    let rest = tokens.dropFirst()
    if head == "[]" {
        guard case .array(let items) = value else { return value }
        if rest.isEmpty { return .array([]) }
        return .array(items.map { dropPath($0, rest) })
    }
    guard case .object(let dict) = value else { return value }
    var out: [String: JSONValue] = [:]
    for (k, v) in dict {
        if rest.isEmpty {
            if head == "*" || k == head { continue }
            out[k] = v
        } else {
            out[k] = (head == "*" || k == head) ? dropPath(v, rest) : v
        }
    }
    return .object(out)
}

public func applyIgnore(_ value: JSONValue, patterns: [String]) -> JSONValue {
    var out = value
    for pat in patterns {
        let tokens = parseIgnorePath(pat)
        if !tokens.isEmpty {
            out = dropPath(out, tokens[...])
        }
    }
    return out
}

private protocol _PerturbableArray {
    func _dropLastElement() -> Any?
}

extension Array: _PerturbableArray {
    func _dropLastElement() -> Any? {
        isEmpty ? nil : Array(dropLast())
    }
}

private protocol _PerturbableStringDict {
    func _dropLastCodePointKey() -> Any?
}

extension Dictionary: _PerturbableStringDict where Key == String {
    func _dropLastCodePointKey() -> Any? {
        guard let lastKey = keys.sorted(by: compareCodePoints).last else { return nil }
        var copy = self
        copy.removeValue(forKey: lastKey)
        return copy
    }
}

private func perturbLive<T>(_ value: T) -> T? {
    if let b = value as? Bool { return (!b) as? T }
    if let i = value as? Int { return (i + 1) as? T }
    if let i = value as? Int8 { return (i &+ 1) as? T }
    if let i = value as? Int16 { return (i &+ 1) as? T }
    if let i = value as? Int32 { return (i &+ 1) as? T }
    if let i = value as? Int64 { return (i + 1) as? T }
    if let u = value as? UInt { return (u + 1) as? T }
    if let u = value as? UInt8 { return (u &+ 1) as? T }
    if let u = value as? UInt16 { return (u &+ 1) as? T }
    if let u = value as? UInt32 { return (u &+ 1) as? T }
    if let u = value as? UInt64 { return (u + 1) as? T }
    if let d = value as? Double, d.isFinite { return (d + 1.0) as? T }
    if let f = value as? Float, f.isFinite { return (f + 1.0) as? T }
    if let s = value as? String { return (s + "x") as? T }
    if let arr = value as? _PerturbableArray, let next = arr._dropLastElement() as? T {
        return next
    }
    if let dict = value as? _PerturbableStringDict, let next = dict._dropLastCodePointKey() as? T {
        return next
    }
    return nil
}

public func perturbSerialized(_ value: JSONValue) -> JSONValue {
    switch value {
    case .null:
        return .string("__perturbed__")
    case .bool(let b):
        return .bool(!b)
    case .int(let i):
        return .int(i + 1)
    case .uint(let u):
        return .uint(u + 1)
    case .double(let d):
        return .double(d + 1.0)
    case .string(let s):
        return .string(s + "x")
    case .array(let items):
        return items.isEmpty ? .array([.string("__perturbed__")]) : .array(Array(items.dropLast()))
    case .object(let dict):
        if dict.isEmpty {
            return .object(["__perturbed__": .int(1)])
        }
        let keys = dict.keys.sorted(by: compareCodePoints)
        let dropKey = keys.last!
        var out = dict
        out.removeValue(forKey: dropKey)
        return .object(out)
    }
}

public enum CheckpointContractError: Error, CustomStringConvertible {
    case invalid(String)

    public var description: String {
        switch self {
        case .invalid(let msg): return msg
        }
    }
}

private func splitCallSuffix(_ name: String) -> (base: String, occStr: String)? {
    guard let hashIdx = name.lastIndex(of: "#") else { return nil }
    let occStr = String(name[name.index(after: hashIdx)...])
    guard !occStr.isEmpty, occStr.unicodeScalars.allSatisfy({ $0.value >= 0x30 && $0.value <= 0x39 }) else {
        return nil
    }
    return (String(name[..<hashIdx]), occStr)
}

private func stageBase(_ eventName: String, contractNames: Set<String>) -> String {
    if contractNames.contains(eventName) { return eventName }
    if let split = splitCallSuffix(eventName) { return split.base }
    return eventName
}

private func validateContractNames(_ parsed: JSONValue, path: String) throws -> Set<String> {
    var seen: Set<String> = []
    if case .object(let obj) = parsed, case .array(let cps) = obj["checkpoints"] {
        for cp in cps {
            guard case .object(let cpObj) = cp, case .string(let name) = cpObj["name"] else { continue }
            if seen.contains(name) {
                throw CheckpointContractError.invalid("contract \(path): duplicate checkpoint name \"\(name)\"")
            }
            seen.insert(name)
        }
    }
    for name in seen.sorted(by: compareCodePoints) {
        if let split = splitCallSuffix(name), seen.contains(split.base) {
            throw CheckpointContractError.invalid(
                "contract \(path): checkpoint name \"\(name)\" looks like call \(split.occStr) of stage \"\(split.base)\", " +
                "whose repeated calls are recorded as \(split.base)#1, \(split.base)#2, ...; rename one of them"
            )
        }
    }
    return seen
}

private func parsePerturbSpec(_ raw: String?, contractNames: Set<String> = []) -> (name: String, occ: Int?)? {
    guard let s = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !s.isEmpty else {
        return nil
    }
    if contractNames.contains(s) {
        return (s, nil)
    }
    if let split = splitCallSuffix(s), !split.base.isEmpty, let occ = Int(split.occStr), occ >= 1 {
        return (split.base, occ)
    }
    return (s, nil)
}

public func errorText(type typeName: String, message: String) -> String {
    let trimmed = message.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? typeName : "\(typeName): \(trimmed)"
}

public func errorText(_ error: Error) -> String {
    let typeName = shortTypeName(error)
    let mirror = Mirror(reflecting: error)
    for child in mirror.children {
        if child.label == "message", let msg = child.value as? String {
            return errorText(type: typeName, message: msg)
        }
    }
    if let loc = error as? LocalizedError, let desc = loc.errorDescription {
        return errorText(type: typeName, message: desc)
    }
    if type(of: error) is CustomStringConvertible.Type {
        return errorText(type: typeName, message: String(describing: error))
    }
    if mirror.displayStyle == .enum {
        return errorText(type: typeName, message: String(describing: error))
    }
    return typeName
}

public func isPlainJSONValue(_ value: Any?) -> Bool {
    guard let val = value else { return true }
    if val is NSNull || val is Bool || val is Int || val is Int64 || val is Double || val is Float || val is NSNumber {
        return true
    }
    if let s = val as? String {
        return !s.hasPrefix("<cycle:") && !s.hasPrefix("<max_depth:")
    }
    if let arr = val as? [Any] {
        return arr.allSatisfy { isPlainJSONValue($0) }
    }
    if let dict = val as? [String: Any] {
        if dict["__type__"] != nil { return false }
        return dict.values.allSatisfy { isPlainJSONValue($0) }
    }
    return false
}

private func extractViewOrIgnore(_ parsed: JSONValue) -> [String: String] {
    var out: [String: String] = [:]
    guard case .object(let obj) = parsed else { return out }
    var hasSharedIgnore = false
    if case .array(let ign) = obj["ignore"], !ign.isEmpty {
        hasSharedIgnore = true
    }
    if case .array(let cps) = obj["checkpoints"] {
        for cp in cps {
            guard case .object(let cpObj) = cp, case .string(let name) = cpObj["name"] else { continue }
            var hasOwnIgnore = false
            if case .array(let cpIgn) = cpObj["ignore"], !cpIgn.isEmpty {
                hasOwnIgnore = true
            }
            var hasView = false
            if case .string(let v) = cpObj["view"], !v.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                hasView = true
            }
            if hasView || hasSharedIgnore || hasOwnIgnore {
                out[name] = "previous checkpoint is recorded through a view or ignore, not its real value"
            }
        }
    }
    return out
}

public struct OldCapture {
    public let byId: [String: [[String: Any]]]
    private let viewOrIgnoreByName: [String: String]
    private let contractNames: Set<String>

    public init(
        byId: [String: [[String: Any]]],
        viewOrIgnoreByName: [String: String] = [:],
        contractNames: Set<String> = []
    ) {
        self.byId = byId
        self.viewOrIgnoreByName = viewOrIgnoreByName
        self.contractNames = contractNames
    }

    public func get(_ id: String, _ stageName: String) -> (value: Any?, reason: String?) {
        let base = stageBase(stageName, contractNames: contractNames)
        if let blocked = viewOrIgnoreByName[base] {
            return (nil, blocked)
        }
        guard let cps = byId[id] else {
            return (nil, "input id not found in old capture")
        }
        guard let cp = cps.first(where: { ($0["name"] as? String) == stageName }) else {
            return (nil, "stage \(stageName) not found in old capture")
        }
        if let err = cp["error"] as? String, !err.isEmpty {
            return (nil, "previous checkpoint errored")
        }
        if (cp["view"] as? Bool) == true {
            return (nil, "previous checkpoint is recorded through a view or ignore, not its real value")
        }
        let val = cp["value"]
        if !isPlainJSONValue(val) {
            return (nil, "previous value is not plain JSON data")
        }
        if val is NSNull {
            return (nil, nil)
        }
        return (val, nil)
    }
}

public func loadOldCapture(_ path: String, contractPath: String? = nil) throws -> OldCapture {
    var byId: [String: [[String: Any]]] = [:]
    let text = try String(contentsOfFile: path, encoding: .utf8)
    for line in text.split(separator: "\n", omittingEmptySubsequences: true) {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }
        if let obj = try JSONSerialization.jsonObject(with: Data(trimmed.utf8)) as? [String: Any],
           let id = obj["id"] as? String,
           let cps = obj["checkpoints"] as? [[String: Any]] {
            byId[id] = cps
        }
    }
    let viewOrIgnore: [String: String]
    let names: Set<String>
    if let cp = contractPath {
        let parsed = try parseJSONFile(cp)
        names = try validateContractNames(parsed, path: cp)
        viewOrIgnore = extractViewOrIgnore(parsed)
    } else {
        viewOrIgnore = CheckpointRecorder.shared.viewOrIgnoreByName
        names = CheckpointRecorder.shared.contractNames
    }
    return OldCapture(byId: byId, viewOrIgnoreByName: viewOrIgnore, contractNames: names)
}

public struct CheckpointEvent {
    public let depth: Int
    public let name: String
    public let value: JSONValue
    public let error: String?
    public let isolated: Bool?
    public let isolatedReason: String?
    public let view: Bool?
}

public final class CheckpointRecorder {
    public static let shared = CheckpointRecorder()

    private var maxDepth: Int = 6
    private var outputPath: String?
    private var contractHash: String?
    private var verifyStampHash: String?
    private var inputsHash: String?
    private var isolatedMode: Bool = false
    private var isolatedFromHash: String?
    private var perturbOverride: String??
    private var perturbMode: String?
    private var notIsolatedByName: [String: String] = [:]
    private var ignoreByName: [String: [String]] = [:]
    internal var viewOrIgnoreByName: [String: String] = [:]
    internal var contractNames: Set<String> = []
    private var recordCount: Int = 0
    private var entryChecked: Int = 0
    private var entryDisagreements: [String] = []
    private var currentId: String?
    private var lastId: String?
    private var rowEntryConfirmedValue: Bool? = nil
    private var currentEvents: [CheckpointEvent] = []
    private var currentCallCounts: [String: Int] = [:]
    private var currentDepth: Int = 0
    private var currentNested: Bool = false
    public private(set) var hasError: Bool = false

    public init() {}

    public func setMaxDepth(_ depth: Int) {
        precondition(depth >= 1, "maxDepth must be >= 1")
        maxDepth = depth
    }

    public func setOutput(_ path: String?) throws {
        outputPath = path
        if let p = path {
            try Data().write(to: URL(fileURLWithPath: p), options: .atomic)
        }
        recordCount = 0
        entryChecked = 0
        entryDisagreements = []
        perturbMode = nil
        notIsolatedByName = [:]
        lastId = nil
        rowEntryConfirmedValue = nil
    }

    public func setIsolated(_ enabled: Bool = true) {
        isolatedMode = enabled
        if !enabled {
            isolatedFromHash = nil
        }
    }

    @discardableResult
    public func setIsolatedFrom(_ path: String) throws -> String {
        isolatedMode = true
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        let h = sha256Hex(data)
        isolatedFromHash = h
        return h
    }

    public func setPerturb(_ spec: String?) {
        perturbOverride = .some(spec)
    }

    @discardableResult
    public func setContract(_ path: String) throws -> String {
        let parsed = try parseJSONFile(path)
        let names = try validateContractNames(parsed, path: path)
        let canonical = canonicalJSON(parsed)
        let hash = sha256Hex(Data(canonical.utf8))
        contractHash = hash
        contractNames = names

        var sharedIgnore: [String] = []
        ignoreByName = [:]
        viewOrIgnoreByName = extractViewOrIgnore(parsed)
        if case .object(let obj) = parsed {
            if case .object(let ser) = obj["serialize"], case .int(let d) = ser["max_depth"] {
                setMaxDepth(Int(d))
            }
            if case .array(let ign) = obj["ignore"] {
                sharedIgnore = ign.compactMap { if case .string(let s) = $0 { return s } else { return nil } }
            }
            if case .array(let cps) = obj["checkpoints"] {
                for cp in cps {
                    if case .object(let cpObj) = cp, case .string(let name) = cpObj["name"] {
                        var own: [String] = []
                        if case .array(let cpIgn) = cpObj["ignore"] {
                            own = cpIgn.compactMap { if case .string(let s) = $0 { return s } else { return nil } }
                        }
                        ignoreByName[name] = sharedIgnore + own.filter { !sharedIgnore.contains($0) }
                    }
                }
            }
        }

        let stampPath = "\(path).verified.json"
        if FileManager.default.fileExists(atPath: stampPath),
           let stampData = try? Data(contentsOf: URL(fileURLWithPath: stampPath)) {
            verifyStampHash = sha256Hex(stampData)
        } else {
            verifyStampHash = nil
        }
        return hash
    }

    @discardableResult
    public func setInputs(_ path: String) throws -> String {
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        let h = sha256Hex(data)
        inputsHash = h
        return h
    }

    public func begin(_ id: String) {
        currentId = id
        rowEntryConfirmedValue = nil
        currentEvents = []
        currentCallCounts = [:]
        currentDepth = 0
        currentNested = false
        hasError = false
    }

    public func confirmEntry(_ matches: Bool) {
        guard let id = currentId ?? lastId else {
            fatalError("confirmEntry() called before begin(id)")
        }
        if let prev = rowEntryConfirmedValue {
            precondition(prev == matches, "conflicting confirmEntry() for \(id): already confirmed as \(prev), got \(matches)")
            return
        }
        rowEntryConfirmedValue = matches
        entryChecked += 1
        if !matches {
            entryDisagreements.append(id)
        }
        if currentId == nil, let target = outputPath {
            try? writeMeta(target)
        }
    }

    private func activePerturb() -> (name: String, occ: Int?)? {
        if let override = perturbOverride {
            return parsePerturbSpec(override, contractNames: contractNames)
        }
        return parsePerturbSpec(ProcessInfo.processInfo.environment["CHECKPOINTS_PERTURB"], contractNames: contractNames)
    }

    private func _recordCheckpoint<T>(
        _ name: String,
        _ value: T,
        error: String?,
        isolated: Bool?,
        isolatedReason: String?,
        view: ((T) -> Any?)? = nil,
        depth: Int
    ) -> T {
        precondition(currentId != nil, "checkpoint() called before begin(id)")
        let occ = (currentCallCounts[name] ?? 0) + 1
        currentCallCounts[name] = occ

        let unisolated = (isolated == false)
        let isoReason = isolatedReason ?? "not isolated"
        if unisolated && notIsolatedByName[name] == nil {
            notIsolatedByName[name] = isoReason
        }
        let isoEventFlag: Bool? = (isolated == true) ? true : (unisolated ? false : nil)

        if let err = error {
            hasError = true
            currentEvents.append(CheckpointEvent(
                depth: depth,
                name: name,
                value: .null,
                error: err,
                isolated: isoEventFlag,
                isolatedReason: unisolated ? isoReason : nil,
                view: view != nil ? true : nil
            ))
            return value
        }

        let patterns = ignoreByName[name] ?? []
        let toSerialize: Any? = view != nil ? view!(value) : value
        var cleanSerialized = serializeCheckpointValue(toSerialize, maxDepth: maxDepth)
        if !patterns.isEmpty {
            cleanSerialized = applyIgnore(cleanSerialized, patterns: patterns)
        }
        var recorded = cleanSerialized
        var returned = value

        if let spec = activePerturb(), spec.name == name, (spec.occ == nil || spec.occ == occ) {
            if view != nil {
                recorded = perturbSerialized(cleanSerialized)
                perturbMode = "recorded"
            } else if let live = perturbLive(value) {
                var liveSerialized = serializeCheckpointValue(live, maxDepth: maxDepth)
                if !patterns.isEmpty {
                    liveSerialized = applyIgnore(liveSerialized, patterns: patterns)
                }
                if canonicalJSON(liveSerialized) != canonicalJSON(cleanSerialized) {
                    recorded = liveSerialized
                    returned = live
                    if perturbMode != "recorded" {
                        perturbMode = "live"
                    }
                } else {
                    recorded = perturbSerialized(cleanSerialized)
                    perturbMode = "recorded"
                }
            } else {
                recorded = perturbSerialized(cleanSerialized)
                perturbMode = "recorded"
            }
        }
        currentEvents.append(CheckpointEvent(
            depth: depth,
            name: name,
            value: recorded,
            error: nil,
            isolated: isoEventFlag,
            isolatedReason: unisolated ? isoReason : nil,
            view: view != nil ? true : nil
        ))
        return returned
    }

    @discardableResult
    public func stage<T>(
        _ name: String,
        isolated: Bool? = nil,
        isolatedReason: String? = nil,
        view: ((T) -> Any?)? = nil,
        _ body: () throws -> T
    ) rethrows -> T {
        precondition(currentId != nil, "stage() called before begin(id)")
        let depth = currentDepth
        if depth > 0 {
            currentNested = true
        }
        currentDepth += 1
        let value: T
        do {
            value = try body()
        } catch {
            currentDepth -= 1
            if isolatedMode || !hasError {
                let unisolated = (isolated == false)
                let isoReason = isolatedReason ?? "not isolated"
                if unisolated && notIsolatedByName[name] == nil {
                    notIsolatedByName[name] = isoReason
                }
                let isoEventFlag: Bool? = (isolated == true) ? true : (unisolated ? false : nil)
                currentCallCounts[name] = (currentCallCounts[name] ?? 0) + 1
                hasError = true
                currentEvents.append(CheckpointEvent(
                    depth: depth,
                    name: name,
                    value: .null,
                    error: errorText(error),
                    isolated: isoEventFlag,
                    isolatedReason: unisolated ? isoReason : nil,
                    view: view != nil ? true : nil
                ))
            }
            throw error
        }
        currentDepth -= 1
        if !isolatedMode && hasError {
            return value
        }
        return _recordCheckpoint(name, value, error: nil, isolated: isolated, isolatedReason: isolatedReason, view: view, depth: depth)
    }

    @discardableResult
    public func checkpoint<T>(
        _ name: String,
        _ value: T,
        error: String? = nil,
        isolated: Bool? = nil,
        isolatedReason: String? = nil,
        view: ((T) -> Any?)? = nil
    ) -> T {
        let depth = currentDepth
        if depth > 0 {
            currentNested = true
        }
        return _recordCheckpoint(name, value, error: error, isolated: isolated, isolatedReason: isolatedReason, view: view, depth: depth)
    }

    @discardableResult
    public func checkpoint(
        _ name: String,
        _ value: Any?,
        error: String? = nil,
        isolated: Bool? = nil,
        isolatedReason: String? = nil,
        view: ((Any?) -> Any?)? = nil
    ) -> Any? {
        let depth = currentDepth
        if depth > 0 {
            currentNested = true
        }
        return _recordCheckpoint(name, value, error: error, isolated: isolated, isolatedReason: isolatedReason, view: view, depth: depth)
    }

    private func numberCheckpoints(_ events: [CheckpointEvent]) -> [CheckpointEvent] {
        var totals: [String: Int] = [:]
        for ev in events {
            totals[ev.name, default: 0] += 1
        }
        var seen: [String: Int] = [:]
        return events.map { ev in
            let finalName: String
            if (totals[ev.name] ?? 0) > 1 {
                let n = (seen[ev.name] ?? 0) + 1
                seen[ev.name] = n
                finalName = "\(ev.name)#\(n)"
            } else {
                finalName = ev.name
            }
            return CheckpointEvent(
                depth: ev.depth,
                name: finalName,
                value: ev.value,
                error: ev.error,
                isolated: ev.isolated,
                isolatedReason: ev.isolatedReason,
                view: ev.view
            )
        }
    }

    private func writeMeta(_ target: String) throws {
        guard let cHash = contractHash else { return }
        let outSha: JSONValue
        if FileManager.default.fileExists(atPath: target),
           let data = try? Data(contentsOf: URL(fileURLWithPath: target)) {
            outSha = .string(sha256Hex(data))
        } else {
            outSha = .null
        }
        var meta: [String: JSONValue] = [
            "contract_sha": .string(cHash),
            "inputs_sha": inputsHash.map { .string($0) } ?? .null,
            "output_sha": outSha,
            "records": .int(Int64(recordCount)),
            "tool": .string("record.swift"),
            "verify_stamp_sha": verifyStampHash.map { .string($0) } ?? .null,
        ]
        if isolatedMode {
            meta["isolated"] = .bool(true)
            if let isoSha = isolatedFromHash {
                meta["isolated_from_sha"] = .string(isoSha)
            }
            let skipped = notIsolatedByName.keys.sorted(by: compareCodePoints).map { k in
                JSONValue.object([
                    "name": .string(k),
                    "reason": .string(notIsolatedByName[k]!),
                ])
            }
            meta["not_isolated"] = .array(skipped)
            if entryChecked > 0 {
                meta["entry_check"] = .object([
                    "checked": .int(Int64(entryChecked)),
                    "disagreements": .array(entryDisagreements.map { .string($0) }),
                ])
            }
        } else {
            meta["entry_check"] = .object([
                "checked": .int(Int64(entryChecked)),
                "disagreements": .array(entryDisagreements.map { .string($0) }),
            ])
        }
        if let pm = perturbMode {
            meta["perturb_mode"] = .string(pm)
        }
        let text = prettyJSON(.object(meta)) + "\n"
        try Data(text.utf8).write(to: URL(fileURLWithPath: "\(target).meta.json"), options: .atomic)
    }

    @discardableResult
    public func end(_ outPath: String? = nil) throws -> String {
        guard let id = currentId else {
            fatalError("end() called before begin(id)")
        }
        let numbered = numberCheckpoints(currentEvents)
        let cps = numbered.map { ev -> JSONValue in
            var obj: [String: JSONValue] = [
                "depth": .int(Int64(ev.depth)),
                "error": ev.error.map { .string($0) } ?? .null,
                "name": .string(ev.name),
                "value": ev.value,
            ]
            if ev.isolated == true {
                obj["isolated"] = .bool(true)
            } else if ev.isolated == false {
                obj["isolated"] = .bool(false)
                if let r = ev.isolatedReason {
                    obj["isolated_reason"] = .string(r)
                }
            }
            if ev.view == true {
                obj["view"] = .bool(true)
            }
            return .object(obj)
        }
        var recObj: [String: JSONValue] = [
            "checkpoints": .array(cps),
            "id": .string(id),
        ]
        if currentNested {
            recObj["nested"] = .bool(true)
        }
        let record = JSONValue.object(recObj)
        let line = canonicalJSON(record) + "\n"
        let target = outPath ?? outputPath
        recordCount += 1
        if let t = target {
            let url = URL(fileURLWithPath: t)
            if !FileManager.default.fileExists(atPath: t) {
                try Data(line.utf8).write(to: url)
            } else {
                let handle = try FileHandle(forWritingTo: url)
                try handle.seekToEnd()
                try handle.write(contentsOf: Data(line.utf8))
                try handle.close()
            }
            try writeMeta(t)
        } else {
            FileHandle.standardOutput.write(Data(line.utf8))
        }
        lastId = id
        currentId = nil
        currentEvents = []
        currentCallCounts = [:]
        currentDepth = 0
        currentNested = false
        return line
    }

    public func finish(_ outPath: String? = nil) throws {
        if let target = outPath ?? outputPath {
            try writeMeta(target)
        }
    }
}
