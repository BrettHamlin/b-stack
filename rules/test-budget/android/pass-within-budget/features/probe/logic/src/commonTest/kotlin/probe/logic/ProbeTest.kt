package probe.logic

import kotlin.test.Test
import kotlin.test.assertEquals

class ProbeTest {
    @Test
    fun doublesAndStopsAtTheLargestNumber() {
        assertEquals(listOf(4, Int.MAX_VALUE), listOf(double(2), double(Int.MAX_VALUE)))
    }
}
