#![cfg(test)]
#[test]
fn doubles() {
    assert_eq!(probe::double(2), 4);
}

#[test]
fn stops_at_the_largest_number() {
    assert_eq!(probe::double(u32::MAX), u32::MAX);
}
