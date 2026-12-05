package probe.logic

import kotlin.test.Test
import kotlin.test.assertEquals

class ProbeTest {
    @Test
    fun doubles() {
        assertEquals(4, double(2))
    }

    @Test
    fun stopsAtTheLargestNumber() {
        assertEquals(Int.MAX_VALUE, double(Int.MAX_VALUE))
    }
}
