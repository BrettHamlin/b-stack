func score(_ values: [Int]) -> Int {
    var total = 0
    if values.count > 1 { total += 1 }
    if values.count > 2 { total += 2 }
    if values.count > 3 { total += 3 }
    if values.count > 4 { total += 4 }
    if values.count > 5 { total += 5 }
    if values.count > 6 { total += 6 }
    if values.count > 7 { total += 7 }
    if values.count > 8 { total += 8 }
    if values.count > 9 { total += 9 }
    if values.count > 10 { total += 10 }
    if values.count > 11 { total += 11 }
    if values.count > 12 { total += 12 }
    return total
}
