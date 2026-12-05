package probe.logic

fun double(value: Int): Int = if (value > Int.MAX_VALUE / 2) Int.MAX_VALUE else value * 2
