import java.io.File
import java.io.FileOutputStream
import java.lang.reflect.Modifier
import java.math.BigDecimal
import java.math.BigInteger
import java.nio.charset.StandardCharsets
import java.nio.file.Files
import java.nio.file.Path
import java.security.MessageDigest
import java.time.Instant
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZonedDateTime
import java.util.Arrays
import java.util.Date
import java.util.LinkedList
import java.util.TreeMap
import kotlin.math.abs
import kotlin.math.truncate

/** Canonical JSON value matching skills/checkpoints/FORMAT.md. */
sealed class JsonValue {
    data object Null : JsonValue()
    data class Bool(val value: Boolean) : JsonValue()
    data class IntVal(val value: Long) : JsonValue()
    data class BigIntVal(val value: BigInteger) : JsonValue()
    data class DoubleVal(val value: Double) : JsonValue()
    data class Str(val value: String) : JsonValue()
    data class Arr(val items: List<JsonValue>) : JsonValue()
    data class Obj(val entries: Map<String, JsonValue>) : JsonValue()

    fun asObject(): Map<String, JsonValue> =
        (this as? Obj)?.entries ?: error("Expected JSON object, got $this")

    fun asArray(): List<JsonValue> =
        (this as? Arr)?.items ?: error("Expected JSON array, got $this")

    fun asString(): String =
        (this as? Str)?.value ?: error("Expected JSON string, got $this")

    fun asBool(): Boolean =
        (this as? Bool)?.value ?: error("Expected JSON boolean, got $this")

    fun asInt(): Int = when (this) {
        is IntVal -> {
            require(value in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong()) { "JSON integer $value out of Int range" }
            value.toInt()
        }
        is BigIntVal -> {
            require(value >= BigInteger.valueOf(Int.MIN_VALUE.toLong()) && value <= BigInteger.valueOf(Int.MAX_VALUE.toLong())) {
                "JSON integer $value out of Int range"
            }
            value.toInt()
        }
        is DoubleVal -> {
            require(value.isFinite() && value == truncate(value) && value >= Int.MIN_VALUE.toDouble() && value <= Int.MAX_VALUE.toDouble()) {
                "JSON number $value is not an Int"
            }
            value.toInt()
        }
        else -> error("Expected JSON integer, got $this")
    }

    fun asLong(): Long = when (this) {
        is IntVal -> value
        is BigIntVal -> value.toLong()
        is DoubleVal -> value.toLong()
        else -> error("Expected JSON long, got $this")
    }

    fun asDouble(): Double = when (this) {
        is DoubleVal -> value
        is IntVal -> value.toDouble()
        is BigIntVal -> value.toDouble()
        else -> error("Expected JSON number, got $this")
    }

    fun toPlainAny(): Any? = when (this) {
        is Null -> null
        is Bool -> value
        is IntVal -> value
        is BigIntVal -> value
        is DoubleVal -> value
        is Str -> value
        is Arr -> items.map { it.toPlainAny() }
        is Obj -> entries.mapValues { it.value.toPlainAny() }
    }
}

fun compareCodePoints(a: String, b: String): Int {
    var i = 0
    var j = 0
    while (i < a.length && j < b.length) {
        val ca = a.codePointAt(i)
        val cb = b.codePointAt(j)
        if (ca != cb) return ca.compareTo(cb)
        i += Character.charCount(ca)
        j += Character.charCount(cb)
    }
    return a.length.compareTo(b.length)
}

private val codePointComparator = Comparator<String> { a, b -> compareCodePoints(a, b) }

private fun escapeJsonString(s: String): String {
    val sb = StringBuilder(s.length + 2)
    sb.append('"')
    var i = 0
    while (i < s.length) {
        val cp = s.codePointAt(i)
        when (cp) {
            0x22 -> sb.append("\\\"")
            0x5C -> sb.append("\\\\")
            0x08 -> sb.append("\\b")
            0x0C -> sb.append("\\f")
            0x0A -> sb.append("\\n")
            0x0D -> sb.append("\\r")
            0x09 -> sb.append("\\t")
            in 0x00..0x1F -> sb.append(String.format("\\u%04x", cp))
            else -> sb.appendCodePoint(cp)
        }
        i += Character.charCount(cp)
    }
    sb.append('"')
    return sb.toString()
}

private fun shortestDecimalDigits(d: Double): Pair<String, Int> {
    // Start from JDK's Double.toString (already shortest for almost all doubles, and at most 1 digit
    // longer on subnormals like 4.9E-324 vs 5e-324), then shorten while exact round-trip holds.
    val absD = abs(d)
    val raw = absD.toString()
    val eIdx = raw.indexOf('E')
    val mantStr = if (eIdx >= 0) raw.substring(0, eIdx) else raw
    var exp = if (eIdx >= 0) raw.substring(eIdx + 1).toInt() else 0
    val dotIdx = mantStr.indexOf('.')
    val allDigits = if (dotIdx >= 0) mantStr.removeRange(dotIdx, dotIdx + 1) else mantStr
    if (dotIdx >= 0) {
        exp += dotIdx - 1
    } else {
        exp += allDigits.length - 1
    }
    var lead = 0
    while (lead < allDigits.length && allDigits[lead] == '0') {
        lead++
        exp--
    }
    var digits = allDigits.substring(lead).trimEnd('0')
    if (digits.isEmpty()) return Pair("0", 0)

    while (digits.length > 1) {
        val prefix = digits.dropLast(1)
        val low = prefix.trimEnd('0')
        val lowSci = if (low.length == 1) "${low}E$exp" else "${low[0]}.${low.substring(1)}E$exp"
        val lowOk = lowSci.toDouble() == absD
        val highInt = BigInteger(prefix).add(BigInteger.ONE).toString()
        val highExp = if (highInt.length > prefix.length) exp + 1 else exp
        val high = highInt.trimEnd('0')
        val highSci = if (high.length == 1) "${high}E$highExp" else "${high[0]}.${high.substring(1)}E$highExp"
        val highOk = highSci.toDouble() == absD
        if (lowOk && highOk) {
            val exact = java.math.BigDecimal(absD)
            val lowDist = exact.subtract(java.math.BigDecimal(lowSci)).abs()
            val highDist = java.math.BigDecimal(highSci).subtract(exact).abs()
            val cmp = lowDist.compareTo(highDist)
            if (cmp < 0 || (cmp == 0 && (prefix.last() - '0') % 2 == 0)) {
                digits = low
            } else {
                digits = high
                exp = highExp
            }
            continue
        }
        if (lowOk) {
            digits = low
            continue
        }
        if (highOk) {
            digits = high
            exp = highExp
            continue
        }
        break
    }
    return Pair(digits, exp)
}

private fun formatDouble(d: Double): String {
    if (d.isNaN()) return escapeJsonString("nan")
    if (d.isInfinite()) return escapeJsonString(if (d < 0) "-inf" else "inf")
    val neg = java.lang.Double.doubleToRawLongBits(d) < 0
    val signPrefix = if (neg) "-" else ""
    if (d == 0.0) return "${signPrefix}0.0"

    val (digits, exp) = shortestDecimalDigits(d)
    if (exp < -4 || exp >= 16) {
        val mant = if (digits.length == 1) digits else "${digits[0]}.${digits.substring(1)}"
        val expSign = if (exp >= 0) "+" else "-"
        val padExp = abs(exp).toString().padStart(2, '0')
        return "${signPrefix}${mant}e${expSign}${padExp}"
    }
    // Fixed-point representation matching Python repr(float): -4 <= exp < 16
    return if (exp >= 0) {
        val intLen = exp + 1
        if (digits.length <= intLen) {
            "${signPrefix}${digits}${"0".repeat(intLen - digits.length)}.0"
        } else {
            "${signPrefix}${digits.substring(0, intLen)}.${digits.substring(intLen)}"
        }
    } else {
        "${signPrefix}0.${"0".repeat(-exp - 1)}${digits}"
    }
}

fun canonicalJson(value: JsonValue): String = when (value) {
    is JsonValue.Null -> "null"
    is JsonValue.Bool -> if (value.value) "true" else "false"
    is JsonValue.IntVal -> value.value.toString()
    is JsonValue.BigIntVal -> value.value.toString()
    is JsonValue.DoubleVal -> formatDouble(value.value)
    is JsonValue.Str -> escapeJsonString(value.value)
    is JsonValue.Arr -> value.items.joinToString(separator = ",", prefix = "[", postfix = "]") { canonicalJson(it) }
    is JsonValue.Obj -> {
        val keys = value.entries.keys.sortedWith(codePointComparator)
        keys.joinToString(separator = ",", prefix = "{", postfix = "}") { k ->
            "${escapeJsonString(k)}:${canonicalJson(value.entries.getValue(k))}"
        }
    }
}

fun prettyJson(value: JsonValue, indent: Int = 0): String {
    val pad = " ".repeat(indent)
    val innerPad = " ".repeat(indent + 2)
    return when (value) {
        is JsonValue.Arr -> {
            if (value.items.isEmpty()) "[]"
            else value.items.joinToString(
                separator = ",\n",
                prefix = "[\n",
                postfix = "\n$pad]"
            ) { "$innerPad${prettyJson(it, indent + 2)}" }
        }
        is JsonValue.Obj -> {
            if (value.entries.isEmpty()) "{}"
            else {
                val keys = value.entries.keys.sortedWith(codePointComparator)
                keys.joinToString(
                    separator = ",\n",
                    prefix = "{\n",
                    postfix = "\n$pad}"
                ) { k -> "$innerPad${escapeJsonString(k)}: ${prettyJson(value.entries.getValue(k), indent + 2)}" }
            }
        }
        else -> canonicalJson(value)
    }
}

private class JsonParser(private val src: String) {
    private var pos = 0

    fun parse(): JsonValue {
        skipWs()
        val v = parseValue()
        skipWs()
        if (pos != src.length) error("Trailing characters at position $pos")
        return v
    }

    private fun skipWs() {
        while (pos < src.length && src[pos] in " \t\r\n") pos++
    }

    private fun parseValue(): JsonValue {
        skipWs()
        if (pos >= src.length) error("Unexpected end of JSON")
        return when (val ch = src[pos]) {
            '{' -> parseObject()
            '[' -> parseArray()
            '"' -> JsonValue.Str(parseString())
            't' -> { expect("true"); JsonValue.Bool(true) }
            'f' -> { expect("false"); JsonValue.Bool(false) }
            'n' -> { expect("null"); JsonValue.Null }
            '-', in '0'..'9' -> parseNumber()
            else -> error("Unexpected character '$ch' at position $pos")
        }
    }

    private fun expect(lit: String) {
        if (!src.startsWith(lit, pos)) error("Expected '$lit' at position $pos")
        pos += lit.length
    }

    private fun parseObject(): JsonValue.Obj {
        pos++ // '{'
        skipWs()
        val out = LinkedHashMap<String, JsonValue>()
        if (pos < src.length && src[pos] == '}') {
            pos++
            return JsonValue.Obj(out)
        }
        while (true) {
            skipWs()
            if (pos >= src.length || src[pos] != '"') error("Expected string key at position $pos")
            val key = parseString()
            skipWs()
            if (pos >= src.length || src[pos] != ':') error("Expected ':' at position $pos")
            pos++
            val value = parseValue()
            out[key] = value
            skipWs()
            if (pos >= src.length) error("Unterminated object")
            when (src[pos]) {
                ',' -> pos++
                '}' -> { pos++; return JsonValue.Obj(out) }
                else -> error("Expected ',' or '}' at position $pos")
            }
        }
    }

    private fun parseArray(): JsonValue.Arr {
        pos++ // '['
        skipWs()
        val out = ArrayList<JsonValue>()
        if (pos < src.length && src[pos] == ']') {
            pos++
            return JsonValue.Arr(out)
        }
        while (true) {
            out.add(parseValue())
            skipWs()
            if (pos >= src.length) error("Unterminated array")
            when (src[pos]) {
                ',' -> pos++
                ']' -> { pos++; return JsonValue.Arr(out) }
                else -> error("Expected ',' or ']' at position $pos")
            }
        }
    }

    private fun parseString(): String {
        pos++ // '"'
        val sb = StringBuilder()
        while (pos < src.length) {
            val ch = src[pos++]
            if (ch == '"') return sb.toString()
            if (ch == '\\') {
                if (pos >= src.length) error("Unterminated escape")
                when (val esc = src[pos++]) {
                    '"' -> sb.append('"')
                    '\\' -> sb.append('\\')
                    '/' -> sb.append('/')
                    'b' -> sb.append('\b')
                    'f' -> sb.append('\u000C')
                    'n' -> sb.append('\n')
                    'r' -> sb.append('\r')
                    't' -> sb.append('\t')
                    'u' -> {
                        if (pos + 4 > src.length) error("Truncated \\u escape")
                        val code = src.substring(pos, pos + 4).toInt(16)
                        pos += 4
                        sb.append(code.toChar())
                    }
                    else -> error("Invalid escape '\\$esc'")
                }
            } else {
                sb.append(ch)
            }
        }
        error("Unterminated string")
    }

    private fun parseNumber(): JsonValue {
        val start = pos
        if (src[pos] == '-') pos++
        while (pos < src.length && src[pos] in '0'..'9') pos++
        var isFloat = false
        if (pos < src.length && src[pos] == '.') {
            isFloat = true
            pos++
            while (pos < src.length && src[pos] in '0'..'9') pos++
        }
        if (pos < src.length && (src[pos] == 'e' || src[pos] == 'E')) {
            isFloat = true
            pos++
            if (pos < src.length && (src[pos] == '+' || src[pos] == '-')) pos++
            while (pos < src.length && src[pos] in '0'..'9') pos++
        }
        val raw = src.substring(start, pos)
        return if (isFloat) {
            JsonValue.DoubleVal(raw.toDouble())
        } else {
            raw.toLongOrNull()?.let { JsonValue.IntVal(it) } ?: JsonValue.BigIntVal(BigInteger(raw))
        }
    }
}

fun parseJson(text: String): JsonValue = JsonParser(text).parse()

fun parseJsonFile(path: String): JsonValue = parseJson(File(path).readText(StandardCharsets.UTF_8))

fun sha256Hex(bytes: ByteArray): String {
    val digest = MessageDigest.getInstance("SHA-256").digest(bytes)
    val sb = StringBuilder(digest.size * 2)
    for (b in digest) {
        sb.append(String.format("%02x", b.toInt() and 0xFF))
    }
    return sb.toString()
}

fun contractSha(path: String): String {
    val canonical = canonicalJson(parseJsonFile(path))
    return sha256Hex(canonical.toByteArray(StandardCharsets.UTF_8))
}

private class IdentityRef(val ref: Any) {
    override fun equals(other: Any?): Boolean = other is IdentityRef && other.ref === ref
    override fun hashCode(): Int = System.identityHashCode(ref)
}

private fun bytesToHex(bytes: ByteArray): String {
    val sb = StringBuilder(bytes.size * 2)
    for (b in bytes) {
        sb.append(String.format("%02x", b.toInt() and 0xFF))
    }
    return sb.toString()
}

private fun shortTypeName(value: Any): String {
    val simple = value.javaClass.simpleName
    if (simple.isNotEmpty()) return simple
    return value.javaClass.name.substringAfterLast('.').substringAfterLast('$')
}

fun serializeCheckpointValue(rawValue: Any?, maxDepth: Int = 6): JsonValue =
    serializeCheckpointValueInternal(rawValue, maxDepth, 0, emptySet())

private fun serializeCheckpointValueInternal(
    rawValue: Any?,
    maxDepth: Int,
    depth: Int,
    seen: Set<IdentityRef>,
): JsonValue {
    if (rawValue == null) return JsonValue.Null
    if (rawValue is JsonValue) return rawValue
    when (rawValue) {
        is Boolean -> return JsonValue.Bool(rawValue)
        is Byte -> return JsonValue.IntVal(rawValue.toLong())
        is Short -> return JsonValue.IntVal(rawValue.toLong())
        is Int -> return JsonValue.IntVal(rawValue.toLong())
        is Long -> return JsonValue.IntVal(rawValue)
        is UByte -> return JsonValue.IntVal(rawValue.toLong())
        is UShort -> return JsonValue.IntVal(rawValue.toLong())
        is UInt -> return JsonValue.IntVal(rawValue.toLong())
        is ULong -> {
            return if (rawValue <= Long.MAX_VALUE.toULong()) JsonValue.IntVal(rawValue.toLong())
            else JsonValue.BigIntVal(BigInteger(rawValue.toString()))
        }
        is BigInteger -> return JsonValue.BigIntVal(rawValue)
        is BigDecimal -> {
            val d = rawValue.toDouble()
            return if (d.isNaN()) JsonValue.Str("nan")
            else if (d.isInfinite()) JsonValue.Str(if (d < 0) "-inf" else "inf")
            else JsonValue.DoubleVal(d)
        }
        is Double -> {
            if (rawValue.isNaN()) return JsonValue.Str("nan")
            if (rawValue.isInfinite()) return JsonValue.Str(if (rawValue < 0) "-inf" else "inf")
            return JsonValue.DoubleVal(rawValue)
        }
        is Float -> {
            val d = rawValue.toDouble()
            if (d.isNaN()) return JsonValue.Str("nan")
            if (d.isInfinite()) return JsonValue.Str(if (d < 0) "-inf" else "inf")
            return JsonValue.DoubleVal(d)
        }
        is String -> return JsonValue.Str(rawValue)
        is Char -> return JsonValue.Str(rawValue.toString())
        is ByteArray -> return JsonValue.Obj(
            mapOf("__type__" to JsonValue.Str("bytes"), "hex" to JsonValue.Str(bytesToHex(rawValue)))
        )
        is Instant, is LocalDate, is LocalDateTime, is OffsetDateTime, is ZonedDateTime -> return JsonValue.Obj(
            mapOf("__type__" to JsonValue.Str(shortTypeName(rawValue)), "iso" to JsonValue.Str(rawValue.toString()))
        )
        is Date -> return JsonValue.Obj(
            mapOf("__type__" to JsonValue.Str("Date"), "iso" to JsonValue.Str(rawValue.toInstant().toString()))
        )
    }

    val normalizedTypeName = when (rawValue) {
        is Map<*, *> -> "dict"
        is Set<*> -> "set"
        is List<*>, is Collection<*>, is Array<*>,
        is IntArray, is LongArray, is ShortArray, is DoubleArray,
        is FloatArray, is BooleanArray, is CharArray -> "list"
        else -> shortTypeName(rawValue)
    }

    val idRef = IdentityRef(rawValue)
    if (idRef in seen) {
        return JsonValue.Str("<cycle:$normalizedTypeName>")
    }
    if (depth >= maxDepth) {
        return JsonValue.Str("<max_depth:$normalizedTypeName>")
    }

    val nextSeen = seen + idRef
    val nextDepth = depth + 1

    when (rawValue) {
        is Map<*, *> -> {
            val out = LinkedHashMap<String, JsonValue>()
            for ((k, v) in rawValue) {
                out[k.toString()] = serializeCheckpointValueInternal(v, maxDepth, nextDepth, nextSeen)
            }
            return JsonValue.Obj(out)
        }
        is Set<*> -> {
            val items = rawValue.map { serializeCheckpointValueInternal(it, maxDepth, nextDepth, nextSeen) }
                .sortedWith { a, b -> compareCodePoints(canonicalJson(a), canonicalJson(b)) }
            return JsonValue.Arr(items)
        }
        is Collection<*> -> {
            return JsonValue.Arr(rawValue.map { serializeCheckpointValueInternal(it, maxDepth, nextDepth, nextSeen) })
        }
        is Array<*> -> {
            return JsonValue.Arr(rawValue.map { serializeCheckpointValueInternal(it, maxDepth, nextDepth, nextSeen) })
        }
        is IntArray -> return JsonValue.Arr(rawValue.map { JsonValue.IntVal(it.toLong()) })
        is LongArray -> return JsonValue.Arr(rawValue.map { JsonValue.IntVal(it) })
        is ShortArray -> return JsonValue.Arr(rawValue.map { JsonValue.IntVal(it.toLong()) })
        is DoubleArray -> return JsonValue.Arr(rawValue.map { serializeCheckpointValueInternal(it, maxDepth, nextDepth, nextSeen) })
        is FloatArray -> return JsonValue.Arr(rawValue.map { serializeCheckpointValueInternal(it, maxDepth, nextDepth, nextSeen) })
        is BooleanArray -> return JsonValue.Arr(rawValue.map { JsonValue.Bool(it) })
        is CharArray -> return JsonValue.Arr(rawValue.map { JsonValue.Str(it.toString()) })
    }

    // Custom class / data class instance
    val out = LinkedHashMap<String, JsonValue>()
    out["__type__"] = JsonValue.Str(shortTypeName(rawValue))
    var cls: Class<*>? = rawValue.javaClass
    while (cls != null && cls != Any::class.java) {
        for (field in cls.declaredFields) {
            if (Modifier.isStatic(field.modifiers) || field.isSynthetic) continue
            if (field.name in out) continue
            field.isAccessible = true
            out[field.name] = serializeCheckpointValueInternal(field.get(rawValue), maxDepth, nextDepth, nextSeen)
        }
        cls = cls.superclass
    }
    return JsonValue.Obj(out)
}

private fun parseIgnorePath(pattern: String): List<String> {
    val tokens = ArrayList<String>()
    for (rawPart in pattern.split('.')) {
        if (rawPart.isEmpty()) continue
        var rest = rawPart
        while (rest.isNotEmpty()) {
            val idx = rest.indexOf("[]")
            if (idx == -1) {
                tokens.add(rest)
                break
            }
            if (idx > 0) tokens.add(rest.substring(0, idx))
            tokens.add("[]")
            rest = rest.substring(idx + 2)
        }
    }
    return tokens
}

private fun dropPath(value: JsonValue, tokens: List<String>, index: Int): JsonValue {
    if (index >= tokens.size) return value
    val head = tokens[index]
    val isLast = index == tokens.lastIndex
    if (head == "[]") {
        if (value !is JsonValue.Arr) return value
        return if (isLast) JsonValue.Arr(emptyList())
        else JsonValue.Arr(value.items.map { dropPath(it, tokens, index + 1) })
    }
    if (value !is JsonValue.Obj) return value
    val out = LinkedHashMap<String, JsonValue>()
    for ((k, v) in value.entries) {
        if (isLast) {
            if (head == "*" || k == head) continue
            out[k] = v
        } else {
            out[k] = if (head == "*" || k == head) dropPath(v, tokens, index + 1) else v
        }
    }
    return JsonValue.Obj(out)
}

fun applyIgnore(value: JsonValue, patterns: List<String>): JsonValue {
    var out = value
    for (pat in patterns) {
        val tokens = parseIgnorePath(pat)
        if (tokens.isNotEmpty()) {
            out = dropPath(out, tokens, 0)
        }
    }
    return out
}

private fun <K, V> copyTreeMapWithout(orig: TreeMap<K, V>, dropKey: Any?): TreeMap<K, V> {
    val copy = TreeMap<K, V>(orig.comparator())
    for ((k, v) in orig) {
        if (k != dropKey) copy[k] = v
    }
    return copy
}

private fun perturbLiveRaw(value: Any?): Any? {
    if (value == null) return null
    return when (value) {
        is Boolean -> !value
        is Byte -> if (value == Byte.MAX_VALUE) null else (value + 1).toByte()
        is Short -> if (value == Short.MAX_VALUE) null else (value + 1).toShort()
        is Int -> if (value == Int.MAX_VALUE) null else value + 1
        is Long -> if (value == Long.MAX_VALUE) null else value + 1L
        is UByte -> if (value == UByte.MAX_VALUE) null else (value + 1u).toUByte()
        is UShort -> if (value == UShort.MAX_VALUE) null else (value + 1u).toUShort()
        is UInt -> if (value == UInt.MAX_VALUE) null else value + 1u
        is ULong -> if (value == ULong.MAX_VALUE) null else value + 1uL
        is Double -> if (value.isFinite() && (value + 1.0).isFinite()) value + 1.0 else null
        is Float -> if (value.isFinite() && (value + 1.0f).isFinite()) value + 1.0f else null
        is String -> value + "x"
        is List<*> -> {
            if (value.isEmpty()) return null
            val cls = value.javaClass
            when {
                cls == ArrayList::class.java -> ArrayList(value.dropLast(1))
                cls == LinkedList::class.java -> LinkedList(value.dropLast(1))
                cls.name == "java.util.Arrays\$ArrayList" ->
                    Arrays.asList(*value.dropLast(1).toTypedArray())
                cls.name == "java.util.Collections\$SingletonList" ->
                    java.util.Collections.emptyList<Any?>()
                else -> null
            }
        }
        is Map<*, *> -> {
            if (value.isEmpty() || !value.keys.all { it is String }) return null
            val strKeys = value.keys.map { it as String }
            val dropKey = strKeys.sortedWith(codePointComparator).last()
            val cls = value.javaClass
            when {
                cls == LinkedHashMap::class.java -> {
                    val copy = LinkedHashMap<Any?, Any?>()
                    for ((k, v) in value) if (k != dropKey) copy[k] = v
                    copy
                }
                cls == HashMap::class.java -> {
                    val copy = HashMap<Any?, Any?>()
                    for ((k, v) in value) if (k != dropKey) copy[k] = v
                    copy
                }
                cls == TreeMap::class.java -> copyTreeMapWithout(value as TreeMap<*, *>, dropKey)
                cls.name == "java.util.Collections\$SingletonMap" ->
                    java.util.Collections.emptyMap<Any?, Any?>()
                else -> null
            }
        }
        else -> null
    }
}

fun perturbSerialized(value: JsonValue): JsonValue = when (value) {
    is JsonValue.Null -> JsonValue.Str("__perturbed__")
    is JsonValue.Bool -> JsonValue.Bool(!value.value)
    is JsonValue.IntVal -> {
        if (value.value == Long.MAX_VALUE) JsonValue.BigIntVal(BigInteger.valueOf(value.value).add(BigInteger.ONE))
        else JsonValue.IntVal(value.value + 1L)
    }
    is JsonValue.BigIntVal -> JsonValue.BigIntVal(value.value.add(BigInteger.ONE))
    is JsonValue.DoubleVal -> JsonValue.DoubleVal(value.value + 1.0)
    is JsonValue.Str -> JsonValue.Str(value.value + "x")
    is JsonValue.Arr -> {
        if (value.items.isEmpty()) JsonValue.Arr(listOf(JsonValue.Str("__perturbed__")))
        else JsonValue.Arr(value.items.dropLast(1))
    }
    is JsonValue.Obj -> {
        if (value.entries.isEmpty()) {
            JsonValue.Obj(mapOf("__perturbed__" to JsonValue.IntVal(1L)))
        } else {
            val dropKey = value.entries.keys.sortedWith(codePointComparator).last()
            JsonValue.Obj(value.entries.filterKeys { it != dropKey })
        }
    }
}

private data class PerturbSpec(val name: String, val occ: Int?)

private fun splitCallSuffix(name: String): Pair<String, String>? {
    val hashIdx = name.lastIndexOf('#')
    if (hashIdx < 0) return null
    val occStr = name.substring(hashIdx + 1)
    if (occStr.isNotEmpty() && occStr.all { it in '0'..'9' }) {
        return name.substring(0, hashIdx) to occStr
    }
    return null
}

private fun stageBase(eventName: String, contractNames: Set<String>): String {
    if (eventName in contractNames) return eventName
    return splitCallSuffix(eventName)?.first ?: eventName
}

private fun validateContractNames(parsed: JsonValue, path: String): Set<String> {
    val seen = LinkedHashSet<String>()
    if (parsed is JsonValue.Obj) {
        val cps = (parsed.entries["checkpoints"] as? JsonValue.Arr)?.items
        if (cps != null) {
            for (cp in cps) {
                if (cp !is JsonValue.Obj) continue
                val name = (cp.entries["name"] as? JsonValue.Str)?.value ?: continue
                if (!seen.add(name)) {
                    throw IllegalArgumentException("contract $path: duplicate checkpoint name \"$name\"")
                }
            }
        }
    }
    for (name in seen.sortedWith(codePointComparator)) {
        val split = splitCallSuffix(name)
        if (split != null && split.first in seen) {
            throw IllegalArgumentException(
                "contract $path: checkpoint name \"$name\" looks like call ${split.second} of stage \"${split.first}\", " +
                    "whose repeated calls are recorded as ${split.first}#1, ${split.first}#2, ...; rename one of them"
            )
        }
    }
    return seen
}

private fun parsePerturbSpec(raw: String?, contractNames: Set<String> = emptySet()): PerturbSpec? {
    val s = raw?.trim() ?: return null
    if (s.isEmpty()) return null
    if (s in contractNames) return PerturbSpec(s, null)
    val split = splitCallSuffix(s)
    if (split != null && split.first.isNotEmpty()) {
        val occ = split.second.toIntOrNull()
        if (occ != null && occ >= 1) return PerturbSpec(split.first, occ)
    }
    return PerturbSpec(s, null)
}

fun errorText(typeName: String, message: String?): String {
    val trimmed = message?.trim() ?: ""
    return if (trimmed.isEmpty()) typeName else "$typeName: $trimmed"
}

fun errorText(error: Throwable): String {
    val typeName = shortTypeName(error)
    return errorText(typeName, error.message)
}

fun isPlainJsonValue(value: JsonValue): Boolean = when (value) {
    is JsonValue.Null, is JsonValue.Bool, is JsonValue.IntVal,
    is JsonValue.BigIntVal, is JsonValue.DoubleVal -> true
    is JsonValue.Str -> !value.value.startsWith("<cycle:") && !value.value.startsWith("<max_depth:")
    is JsonValue.Arr -> value.items.all { isPlainJsonValue(it) }
    is JsonValue.Obj -> {
        if ("__type__" in value.entries) false
        else value.entries.values.all { isPlainJsonValue(it) }
    }
}

private fun extractViewOrIgnore(parsed: JsonValue): Map<String, String> {
    val out = LinkedHashMap<String, String>()
    if (parsed !is JsonValue.Obj) return out
    val hasSharedIgnore = (parsed.entries["ignore"] as? JsonValue.Arr)?.items?.isNotEmpty() == true
    val cps = (parsed.entries["checkpoints"] as? JsonValue.Arr)?.items ?: return out
    for (cp in cps) {
        if (cp !is JsonValue.Obj) continue
        val name = (cp.entries["name"] as? JsonValue.Str)?.value ?: continue
        val hasOwnIgnore = (cp.entries["ignore"] as? JsonValue.Arr)?.items?.isNotEmpty() == true
        val hasView = (cp.entries["view"] as? JsonValue.Str)?.value?.trim()?.isNotEmpty() == true
        if (hasView || hasSharedIgnore || hasOwnIgnore) {
            out[name] = "previous checkpoint is recorded through a view or ignore, not its real value"
        }
    }
    return out
}

data class OldStageLookup(val ok: Boolean, val value: Any? = null, val reason: String? = null)

class OldCapture(
    val byId: Map<String, List<Map<String, JsonValue>>>,
    private val viewOrIgnoreByName: Map<String, String> = emptyMap(),
    private val contractNames: Set<String> = emptySet(),
) {
    fun get(id: String, stageName: String): OldStageLookup {
        val base = stageBase(stageName, contractNames)
        val blocked = viewOrIgnoreByName[base]
        if (blocked != null) return OldStageLookup(ok = false, reason = blocked)
        val cps = byId[id] ?: return OldStageLookup(ok = false, reason = "input id not found in old capture")
        val cp = cps.firstOrNull { (it["name"] as? JsonValue.Str)?.value == stageName }
            ?: return OldStageLookup(ok = false, reason = "stage $stageName not found in old capture")
        val err = (cp["error"] as? JsonValue.Str)?.value
        if (!err.isNullOrEmpty()) return OldStageLookup(ok = false, reason = "previous checkpoint errored")
        if ((cp["view"] as? JsonValue.Bool)?.value == true) {
            return OldStageLookup(ok = false, reason = "previous checkpoint is recorded through a view or ignore, not its real value")
        }
        val rawVal = cp["value"] ?: JsonValue.Null
        if (!isPlainJsonValue(rawVal)) {
            return OldStageLookup(ok = false, reason = "previous value is not plain JSON data")
        }
        return OldStageLookup(ok = true, value = rawVal.toPlainAny())
    }
}

fun loadOldCapture(path: String, contractPath: String? = null): OldCapture {
    val byId = LinkedHashMap<String, List<Map<String, JsonValue>>>()
    for (line in File(path).readLines(StandardCharsets.UTF_8)) {
        val trimmed = line.trim()
        if (trimmed.isEmpty()) continue
        val obj = parseJson(trimmed) as? JsonValue.Obj ?: continue
        val id = (obj.entries["id"] as? JsonValue.Str)?.value ?: continue
        val cps = (obj.entries["checkpoints"] as? JsonValue.Arr)?.items
            ?.mapNotNull { (it as? JsonValue.Obj)?.entries }
            ?: emptyList()
        byId[id] = cps
    }
    val viewOrIgnore: Map<String, String>
    val names: Set<String>
    if (contractPath != null) {
        val parsed = parseJsonFile(contractPath)
        names = validateContractNames(parsed, contractPath)
        viewOrIgnore = extractViewOrIgnore(parsed)
    } else {
        viewOrIgnore = CheckpointRecorder.shared.viewOrIgnoreByName
        names = CheckpointRecorder.shared.contractNames
    }
    return OldCapture(byId, viewOrIgnore, names)
}

data class CheckpointEvent(
    val name: String,
    val value: JsonValue,
    val error: String?,
    val isolated: Boolean? = null,
    val isolatedReason: String? = null,
    val view: Boolean? = null,
    val depth: Int = 0,
)

class CheckpointRecorder {
    companion object {
        val shared = CheckpointRecorder()
    }

    private var maxDepth: Int = 6
    private var outputPath: String? = null
    private var contractHash: String? = null
    private var verifyStampHash: String? = null
    private var inputsHash: String? = null
    private var isolatedMode: Boolean = false
    private var isolatedFromHash: String? = null
    private var hasPerturbOverride: Boolean = false
    private var perturbOverride: String? = null
    private var perturbMode: String? = null
    private val notIsolatedByName = LinkedHashMap<String, String>()
    private val ignoreByName = LinkedHashMap<String, List<String>>()
    internal var viewOrIgnoreByName: Map<String, String> = emptyMap()
    internal var contractNames: Set<String> = emptySet()
    private val startedTargets = HashSet<String>()
    private var recordCount: Int = 0
    private var entryChecked: Int = 0
    private val entryDisagreements = ArrayList<String>()
    private var currentId: String? = null
    private var lastId: String? = null
    private var rowEntryConfirmedValue: Boolean? = null
    private val currentEvents = ArrayList<CheckpointEvent>()
    private val currentCallCounts = LinkedHashMap<String, Int>()
    private var currentDepth: Int = 0
    private var currentNested: Boolean = false
    var hasError: Boolean = false
        private set

    private fun resolveTarget(path: String): String {
        var cur = Path.of(path).toAbsolutePath()
        for (hop in 0..16) {
            val parent = cur.parent
            val base = cur.fileName
            val candidate = if (parent != null && base != null) {
                try {
                    parent.toRealPath().resolve(base)
                } catch (_: Exception) {
                    cur
                }
            } else {
                cur
            }
            try {
                return candidate.toRealPath().toString()
            } catch (_: Exception) {
                if (Files.isSymbolicLink(candidate)) {
                    val target = try {
                        Files.readSymbolicLink(candidate)
                    } catch (_: Exception) {
                        return candidate.toString()
                    }
                    cur = if (target.isAbsolute) target else (candidate.parent ?: Path.of(".")).resolve(target)
                    continue
                }
                return candidate.toString()
            }
        }
        error("symlink resolution exceeded 16 hops for $path")
    }

    fun setMaxDepth(depth: Int) {
        require(depth >= 1) { "maxDepth must be >= 1" }
        maxDepth = depth
    }

    fun setOutput(path: String?) {
        outputPath = path
        if (path != null) {
            val file = File(path)
            file.parentFile?.mkdirs()
            file.writeBytes(ByteArray(0))
            startedTargets.add(resolveTarget(path))
        }
        recordCount = 0
        entryChecked = 0
        entryDisagreements.clear()
        perturbMode = null
        notIsolatedByName.clear()
        lastId = null
        rowEntryConfirmedValue = null
    }

    fun setIsolated(enabled: Boolean = true) {
        isolatedMode = enabled
        if (!enabled) isolatedFromHash = null
    }

    fun setIsolatedFrom(path: String): String {
        isolatedMode = true
        val h = sha256Hex(File(path).readBytes())
        isolatedFromHash = h
        return h
    }

    fun setPerturb(spec: String?) {
        hasPerturbOverride = true
        perturbOverride = spec
    }

    fun setContract(path: String): String {
        val parsed = parseJsonFile(path)
        val names = validateContractNames(parsed, path)
        val hash = sha256Hex(canonicalJson(parsed).toByteArray(StandardCharsets.UTF_8))
        contractHash = hash
        contractNames = names

        val sharedIgnore = ArrayList<String>()
        ignoreByName.clear()
        viewOrIgnoreByName = extractViewOrIgnore(parsed)
        if (parsed is JsonValue.Obj) {
            val ser = parsed.entries["serialize"] as? JsonValue.Obj
            val d = ser?.entries?.get("max_depth") as? JsonValue.IntVal
            if (d != null) setMaxDepth(d.value.toInt())
            val ign = parsed.entries["ignore"] as? JsonValue.Arr
            if (ign != null) {
                for (item in ign.items) {
                    if (item is JsonValue.Str) sharedIgnore.add(item.value)
                }
            }
            val cps = parsed.entries["checkpoints"] as? JsonValue.Arr
            if (cps != null) {
                for (cp in cps.items) {
                    if (cp !is JsonValue.Obj) continue
                    val name = (cp.entries["name"] as? JsonValue.Str)?.value ?: continue
                    val own = ArrayList<String>()
                    val cpIgn = cp.entries["ignore"] as? JsonValue.Arr
                    if (cpIgn != null) {
                        for (item in cpIgn.items) {
                            if (item is JsonValue.Str) own.add(item.value)
                        }
                    }
                    ignoreByName[name] = sharedIgnore + own.filter { it !in sharedIgnore }
                }
            }
        }

        val stampFile = File("$path.verified.json")
        verifyStampHash = if (stampFile.isFile) sha256Hex(stampFile.readBytes()) else null
        return hash
    }

    fun setInputs(path: String): String {
        val h = sha256Hex(File(path).readBytes())
        inputsHash = h
        return h
    }

    fun begin(id: String) {
        currentId = id
        rowEntryConfirmedValue = null
        currentEvents.clear()
        currentCallCounts.clear()
        currentDepth = 0
        currentNested = false
        hasError = false
    }

    fun confirmEntry(matches: Boolean) {
        val id = currentId ?: lastId ?: error("confirmEntry() called before begin(id)")
        val prev = rowEntryConfirmedValue
        if (prev != null) {
            check(prev == matches) { "conflicting confirmEntry() for $id: already confirmed as $prev, got $matches" }
            return
        }
        rowEntryConfirmedValue = matches
        entryChecked += 1
        if (!matches) {
            entryDisagreements.add(id)
        }
        val target = outputPath
        if (currentId == null && target != null) {
            writeMeta(target)
        }
    }

    private fun activePerturb(): PerturbSpec? {
        val raw = if (hasPerturbOverride) perturbOverride else System.getenv("CHECKPOINTS_PERTURB")
        return parsePerturbSpec(raw, contractNames)
    }

    private fun resolveIsolatedReason(isolated: Boolean?, isolatedReason: String?): String {
        if (isolated == false && isolatedReason != null) {
            require(isolatedReason.trim().isNotEmpty()) { "isolatedReason must be non-empty" }
            return isolatedReason
        }
        return isolatedReason ?: "not isolated"
    }

    @PublishedApi
    internal fun enterStage(): Int {
        check(currentId != null) { "stage() called before begin(id)" }
        val depth = currentDepth
        if (depth > 0) currentNested = true
        currentDepth += 1
        return depth
    }

    @PublishedApi
    internal fun exitStage() {
        currentDepth -= 1
    }

    @PublishedApi
    internal fun shouldSkipAfterError(): Boolean = !isolatedMode && hasError

    @PublishedApi
    internal fun <T> recordCheckpointInternal(
        name: String,
        value: T,
        error: String?,
        isolated: Boolean?,
        isolatedReason: String?,
        view: ((T) -> Any?)? = null,
        depth: Int? = null,
        acceptLive: (Any) -> T?,
    ): T {
        check(currentId != null) { "checkpoint() called before begin(id)" }
        val resolvedDepth = depth ?: currentDepth
        if (resolvedDepth > 0) currentNested = true
        val unisolated = isolated == false
        val isoReason = resolveIsolatedReason(isolated, isolatedReason)
        val isoEventFlag: Boolean? = if (isolated == true) true else if (unisolated) false else null

        if (error != null) {
            val occ = (currentCallCounts[name] ?: 0) + 1
            currentCallCounts[name] = occ
            if (unisolated && name !in notIsolatedByName) {
                notIsolatedByName[name] = isoReason
            }
            hasError = true
            currentEvents.add(
                CheckpointEvent(
                    name = name,
                    value = JsonValue.Null,
                    error = error,
                    isolated = isoEventFlag,
                    isolatedReason = if (unisolated) isoReason else null,
                    view = if (view != null) true else null,
                    depth = resolvedDepth,
                )
            )
            return value
        }

        // Evaluate view() before bumping currentCallCounts so a throwing view inside stage() is counted only once.
        val toSerialize: Any? = if (view != null) view(value) else value
        val occ = (currentCallCounts[name] ?: 0) + 1
        currentCallCounts[name] = occ
        if (unisolated && name !in notIsolatedByName) {
            notIsolatedByName[name] = isoReason
        }

        val patterns = ignoreByName[name] ?: emptyList()
        var cleanSerialized = serializeCheckpointValue(toSerialize, maxDepth = maxDepth)
        if (patterns.isNotEmpty()) {
            cleanSerialized = applyIgnore(cleanSerialized, patterns)
        }
        var recorded = cleanSerialized
        var returned = value

        val spec = activePerturb()
        if (spec != null && spec.name == name && (spec.occ == null || spec.occ == occ)) {
            if (view != null) {
                recorded = perturbSerialized(cleanSerialized)
                perturbMode = "recorded"
            } else {
                val rawNext = perturbLiveRaw(value)
                val liveNext = if (rawNext != null) acceptLive(rawNext) else null
                if (liveNext != null) {
                    var liveSerialized = serializeCheckpointValue(liveNext, maxDepth = maxDepth)
                    if (patterns.isNotEmpty()) {
                        liveSerialized = applyIgnore(liveSerialized, patterns)
                    }
                    if (canonicalJson(liveSerialized) != canonicalJson(cleanSerialized)) {
                        recorded = liveSerialized
                        returned = liveNext
                        if (perturbMode != "recorded") {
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
        }

        currentEvents.add(
            CheckpointEvent(
                name = name,
                value = recorded,
                error = null,
                isolated = isoEventFlag,
                isolatedReason = if (unisolated) isoReason else null,
                view = if (view != null) true else null,
                depth = resolvedDepth,
            )
        )
        return returned
    }

    @PublishedApi
    internal fun recordStageError(
        name: String,
        err: Throwable,
        isolated: Boolean?,
        isolatedReason: String?,
        hasView: Boolean,
        depth: Int,
    ) {
        val unisolated = isolated == false
        val isoReason = resolveIsolatedReason(isolated, isolatedReason)
        if (unisolated && name !in notIsolatedByName) {
            notIsolatedByName[name] = isoReason
        }
        val isoEventFlag: Boolean? = if (isolated == true) true else if (unisolated) false else null
        currentCallCounts[name] = (currentCallCounts[name] ?: 0) + 1
        hasError = true
        currentEvents.add(
            CheckpointEvent(
                name = name,
                value = JsonValue.Null,
                error = errorText(err),
                isolated = isoEventFlag,
                isolatedReason = if (unisolated) isoReason else null,
                view = if (hasView) true else null,
                depth = depth,
            )
        )
    }

    // `stage` is typed (`inline reified`), so one-entry `mapOf`/`listOf` results perturb live to empty
    // collections with zero unchecked-cast suppressions. If the compiler says
    // `cannot use 'Nothing' as reified type parameter`, the block always throws: call `stageAny` instead.
    // Also use `stageAny` from `fun <T>` wrappers. There, and from Java, a one-entry `mapOf`/`listOf`
    // or `Map.of` gets `perturbation: recorded`, so return a `LinkedHashMap`/`ArrayList` where leaks matter.
    @JvmName("stageBlock")
    inline fun <reified T> stage(name: String, crossinline block: () -> T): T =
        stage(name, isolated = null, isolatedReason = null, view = null, block = block)

    inline fun <reified T> stage(
        name: String,
        isolated: Boolean? = null,
        isolatedReason: String? = null,
        noinline view: ((T) -> Any?)? = null,
        crossinline block: () -> T,
    ): T {
        val depth = enterStage()
        var exited = false
        return try {
            val value = block()
            exitStage()
            exited = true
            if (shouldSkipAfterError()) return value
            recordCheckpointInternal(
                name = name,
                value = value,
                error = null,
                isolated = isolated,
                isolatedReason = isolatedReason,
                view = view,
                depth = depth,
                acceptLive = { next -> next as? T },
            )
        } catch (err: Throwable) {
            if (!exited) exitStage()
            if (!shouldSkipAfterError()) {
                recordStageError(name, err, isolated, isolatedReason, hasView = view != null, depth = depth)
            }
            throw err
        }
    }

    @JvmName("stageAnyBlock")
    fun <T> stageAny(name: String, block: () -> T): T =
        stageAny(name, isolated = null, isolatedReason = null, view = null, block = block)

    @JvmOverloads
    fun <T> stageAny(
        name: String,
        isolated: Boolean? = null,
        isolatedReason: String? = null,
        view: ((T) -> Any?)? = null,
        block: () -> T,
    ): T {
        val depth = enterStage()
        var exited = false
        return try {
            val value = block()
            exitStage()
            exited = true
            if (shouldSkipAfterError()) return value
            recordCheckpointInternal(
                name = name,
                value = value,
                error = null,
                isolated = isolated,
                isolatedReason = isolatedReason,
                view = view,
                depth = depth,
                acceptLive = { next ->
                    if (value != null && next.javaClass == value.javaClass) value.javaClass.cast(next) else null
                },
            )
        } catch (err: Throwable) {
            if (!exited) exitStage()
            if (!shouldSkipAfterError()) {
                recordStageError(name, err, isolated, isolatedReason, hasView = view != null, depth = depth)
            }
            throw err
        }
    }

    @JvmName("stage")
    fun <T> stageForJava(name: String, block: () -> T): T = stageAny(name, block = block)

    @JvmOverloads
    fun <T> checkpointAny(
        name: String,
        value: T,
        error: String? = null,
        isolated: Boolean? = null,
        isolatedReason: String? = null,
        view: ((T) -> Any?)? = null,
    ): T = recordCheckpointInternal(
        name = name,
        value = value,
        error = error,
        isolated = isolated,
        isolatedReason = isolatedReason,
        view = view,
        acceptLive = { next ->
            if (value != null && next.javaClass == value.javaClass) value.javaClass.cast(next) else null
        },
    )

    @JvmName("checkpoint")
    fun <T> checkpointForJava(name: String, value: T): T = checkpointAny(name, value)

    @JvmName("checkpoint")
    fun <T> checkpointForJava(name: String, value: T, error: String?): T = checkpointAny(name, value, error = error)

    @JvmName("checkpointNull")
    fun checkpoint(
        name: String,
        value: Nothing?,
        error: String? = null,
        isolated: Boolean? = null,
        isolatedReason: String? = null,
        view: ((Nothing?) -> Any?)? = null,
    ): Nothing? = recordCheckpointInternal(
        name = name,
        value = null,
        error = error,
        isolated = isolated,
        isolatedReason = isolatedReason,
        view = view,
        acceptLive = { null },
    )

    inline fun <reified T> checkpoint(
        name: String,
        value: T,
        error: String? = null,
        isolated: Boolean? = null,
        isolatedReason: String? = null,
        noinline view: ((T) -> Any?)? = null,
    ): T = recordCheckpointInternal(
        name = name,
        value = value,
        error = error,
        isolated = isolated,
        isolatedReason = isolatedReason,
        view = view,
        acceptLive = { next -> next as? T },
    )

    private fun numberCheckpoints(events: List<CheckpointEvent>): List<CheckpointEvent> {
        val totals = LinkedHashMap<String, Int>()
        for (ev in events) {
            totals[ev.name] = (totals[ev.name] ?: 0) + 1
        }
        val seen = LinkedHashMap<String, Int>()
        return events.map { ev ->
            val finalName = if ((totals[ev.name] ?: 0) > 1) {
                val n = (seen[ev.name] ?: 0) + 1
                seen[ev.name] = n
                "${ev.name}#$n"
            } else {
                ev.name
            }
            ev.copy(name = finalName)
        }
    }

    private fun writeMeta(target: String) {
        val cHash = contractHash ?: return
        val targetFile = File(target)
        val outSha: JsonValue = if (targetFile.isFile) JsonValue.Str(sha256Hex(targetFile.readBytes())) else JsonValue.Null
        val meta = LinkedHashMap<String, JsonValue>()
        meta["contract_sha"] = JsonValue.Str(cHash)
        meta["inputs_sha"] = inputsHash?.let { JsonValue.Str(it) } ?: JsonValue.Null
        meta["output_sha"] = outSha
        meta["records"] = JsonValue.IntVal(recordCount.toLong())
        meta["tool"] = JsonValue.Str("record.kt")
        meta["verify_stamp_sha"] = verifyStampHash?.let { JsonValue.Str(it) } ?: JsonValue.Null

        if (isolatedMode) {
            meta["isolated"] = JsonValue.Bool(true)
            isolatedFromHash?.let { meta["isolated_from_sha"] = JsonValue.Str(it) }
            val skipped = notIsolatedByName.keys.sortedWith(codePointComparator).map { k ->
                JsonValue.Obj(
                    mapOf(
                        "name" to JsonValue.Str(k),
                        "reason" to JsonValue.Str(notIsolatedByName.getValue(k)),
                    )
                )
            }
            meta["not_isolated"] = JsonValue.Arr(skipped)
            if (entryChecked > 0) {
                meta["entry_check"] = JsonValue.Obj(
                    mapOf(
                        "checked" to JsonValue.IntVal(entryChecked.toLong()),
                        "disagreements" to JsonValue.Arr(entryDisagreements.map { JsonValue.Str(it) }),
                    )
                )
            }
        } else {
            meta["entry_check"] = JsonValue.Obj(
                mapOf(
                    "checked" to JsonValue.IntVal(entryChecked.toLong()),
                    "disagreements" to JsonValue.Arr(entryDisagreements.map { JsonValue.Str(it) }),
                )
            )
        }
        perturbMode?.let { meta["perturb_mode"] = JsonValue.Str(it) }

        val text = prettyJson(JsonValue.Obj(meta)) + "\n"
        File("$target.meta.json").writeText(text, StandardCharsets.UTF_8)
    }

    @JvmOverloads
    fun end(outPath: String? = null): String {
        val id = currentId ?: error("end() called before begin(id)")
        val numbered = numberCheckpoints(currentEvents)
        val cps = numbered.map { ev ->
            val obj = LinkedHashMap<String, JsonValue>()
            obj["depth"] = JsonValue.IntVal(ev.depth.toLong())
            obj["error"] = ev.error?.let { JsonValue.Str(it) } ?: JsonValue.Null
            if (ev.isolated == true) {
                obj["isolated"] = JsonValue.Bool(true)
            } else if (ev.isolated == false) {
                obj["isolated"] = JsonValue.Bool(false)
                ev.isolatedReason?.let { obj["isolated_reason"] = JsonValue.Str(it) }
            }
            obj["name"] = JsonValue.Str(ev.name)
            obj["value"] = ev.value
            if (ev.view == true) {
                obj["view"] = JsonValue.Bool(true)
            }
            JsonValue.Obj(obj)
        }
        val recFields = LinkedHashMap<String, JsonValue>()
        recFields["checkpoints"] = JsonValue.Arr(cps)
        recFields["id"] = JsonValue.Str(id)
        if (currentNested) {
            recFields["nested"] = JsonValue.Bool(true)
        }
        val record = JsonValue.Obj(recFields)
        val line = canonicalJson(record) + "\n"
        val target = outPath ?: outputPath
        recordCount += 1
        if (target != null) {
            val file = File(target)
            file.parentFile?.mkdirs()
            val resolved = resolveTarget(target)
            val bytes = line.toByteArray(StandardCharsets.UTF_8)
            if (resolved in startedTargets) {
                FileOutputStream(file, true).use { it.write(bytes) }
            } else {
                FileOutputStream(file, false).use { it.write(bytes) }
                startedTargets.add(resolved)
            }
            writeMeta(target)
        } else {
            System.out.print(line)
            System.out.flush()
        }
        lastId = id
        currentId = null
        currentEvents.clear()
        currentCallCounts.clear()
        currentDepth = 0
        currentNested = false
        return line
    }

    @JvmOverloads
    fun finish(outPath: String? = null) {
        val target = outPath ?: outputPath
        if (target != null) {
            writeMeta(target)
        }
    }
}
