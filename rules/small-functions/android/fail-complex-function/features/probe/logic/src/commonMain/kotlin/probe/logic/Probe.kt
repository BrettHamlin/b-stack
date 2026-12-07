package probe.logic

fun score(values: List<Int>): Int {
    var total = 0
    if (values.size > 1) {
        total += 1
    }
    if (values.size > 2) {
        total += 2
    }
    if (values.size > 3) {
        total += 3
    }
    if (values.size > 4) {
        total += 4
    }
    if (values.size > 5) {
        total += 5
    }
    if (values.size > 6) {
        total += 6
    }
    if (values.size > 7) {
        total += 7
    }
    if (values.size > 8) {
        total += 8
    }
    if (values.size > 9) {
        total += 9
    }
    if (values.size > 10) {
        total += 10
    }
    if (values.size > 11) {
        total += 11
    }
    if (values.size > 12) {
        total += 12
    }
    return total
}
