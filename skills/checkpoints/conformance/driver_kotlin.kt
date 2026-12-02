import java.io.File
import java.nio.charset.StandardCharsets

data class Point(val y: Int, val x: Int)

class Node(val label: String) {
    var next: Node? = null
}

class OrderError(message: String) : Exception(message)

fun main(args: Array<String>) {
    val contractPath = args[0]
    val inputsPath = args[1]
    val outPath = args[2]
    val isolatedFrom: String? = if (args.size >= 5 && args[3] == "--isolated-from") args[4] else null

    val rec = CheckpointRecorder.shared
    rec.setContract(contractPath)
    rec.setInputs(inputsPath)
    if (isolatedFrom != null) {
        rec.setIsolatedFrom(isolatedFrom)
    }
    rec.setOutput(outPath)

    val isIso = isolatedFrom != null
    for (line in File(inputsPath).readLines(StandardCharsets.UTF_8).filter { it.isNotBlank() }) {
        val row = parseJson(line).asObject()
        val id = row["id"]!!.asString()
        val caseName = row["case"]!!.asString()
        rec.begin(id)
        when (caseName) {
            "all" -> {
                rec.checkpoint(
                    "primitives",
                    mapOf(
                        "zero" to 0,
                        "int" to -42,
                        "float" to 3.5,
                        "bool_t" to true,
                        "bool_f" to false,
                        "null" to null,
                        "str" to "café \"😀\"\n\t\\",
                        "nan" to Double.NaN,
                        "inf" to Double.POSITIVE_INFINITY,
                        "ninf" to Double.NEGATIVE_INFINITY,
                        "sci_small" to 1e-7,
                        "sci_huge" to 1.5e300,
                        "sci_e21" to 1e21,
                        "f_1e_5" to 1e-5,
                        "f_0001" to 0.0001,
                        "f_1_5e_10" to 1.5e-10,
                        "f_subnorm" to 5e-324,
                        "f_max" to 1.7976931348623157e308,
                        "f_neg0" to -0.0,
                        "bytes" to byteArrayOf(0x00, 0x0F, 0xDE.toByte(), 0xAD.toByte(), 0xBE.toByte(), 0xEF.toByte()),
                    ),
                    isolated = if (isIso) false else null,
                    isolatedReason = if (isIso) "no earlier checkpoint" else null,
                )
                rec.checkpoint(
                    "ordering",
                    mapOf(
                        "uni" to mapOf("\uD83D\uDE00" to 1, "\uFFFD" to 2),
                        "str_set" to setOf("\uD83D\uDE00", "\uFFFD"),
                        "int_set" to setOf(3, 1, 2),
                        "float_set" to setOf(1e-5, 0.01, 0.0001, 1.5e-10, 5e-324, 1.7976931348623157e308),
                        "obj" to Point(y = 2, x = 1),
                    ),
                )
                val node = Node("root")
                node.next = node
                rec.checkpoint(
                    "limits",
                    mapOf(
                        "dict" to mapOf("a" to mapOf("b" to mapOf("c" to 1))),
                        "arr" to mapOf("a" to mapOf("b" to listOf(1))),
                        "set" to mapOf("a" to mapOf("b" to setOf(1))),
                        "cycle" to node,
                    ),
                )
                rec.checkpoint(
                    "ignored",
                    mapOf(
                        "trace" to 99,
                        "keep" to 1,
                        "items" to listOf(mapOf("tmp" to 1, "v" to 2)),
                        "nested" to mapOf("secret" to "x", "ok" to 2),
                    ),
                )
                rec.checkpoint("step", 10)
                rec.checkpoint("mid", mapOf("k" to "v"), isolated = if (isIso) true else null)
                rec.checkpoint("step", 20)
                rec.checkpoint("flag", true)
                rec.checkpoint("label", "hi")
                rec.checkpoint("items_list", listOf(1, 2, 3))
                rec.checkpoint("empty_list", emptyList<Int>())
                rec.checkpoint("empty_dict", emptyMap<String, Int>())
                rec.checkpoint("nil_val", null)
                rec.checkpoint("sci_val", 1e-7)
                rec.checkpoint("big_int", 1L shl 60)
                rec.checkpoint("parse#1", 7)
                if (isolatedFrom == null) rec.confirmEntry(true)
            }
            "err_msg" -> {
                rec.checkpoint("err", null, error = errorText(OrderError("  bad input  ")))
                if (isolatedFrom == null) rec.confirmEntry(true)
            }
            "err_empty" -> {
                rec.checkpoint("err", null, error = errorText(OrderError("")))
                if (isolatedFrom == null) rec.confirmEntry(true)
            }
        }
        rec.end()
    }
    rec.finish()
}
