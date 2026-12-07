#![no_std]
#[clippy::cognitive_complexity = "100"]
pub fn score(values: &[u32]) -> u32 {
    let mut total: u32 = 0;
    if values.len() > 1 {
        total = total.wrapping_add(1);
    }
    if values.len() > 2 {
        total = total.wrapping_add(2);
    }
    if values.len() > 3 {
        total = total.wrapping_add(3);
    }
    if values.len() > 4 {
        total = total.wrapping_add(4);
    }
    if values.len() > 5 {
        total = total.wrapping_add(5);
    }
    if values.len() > 6 {
        total = total.wrapping_add(6);
    }
    if values.len() > 7 {
        total = total.wrapping_add(7);
    }
    if values.len() > 8 {
        total = total.wrapping_add(8);
    }
    if values.len() > 9 {
        total = total.wrapping_add(9);
    }
    if values.len() > 10 {
        total = total.wrapping_add(10);
    }
    if values.len() > 11 {
        total = total.wrapping_add(11);
    }
    if values.len() > 12 {
        total = total.wrapping_add(12);
    }
    total
}
