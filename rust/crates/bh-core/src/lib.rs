//! Core deterministic domain logic for tmos-bargain-hunter.

pub mod catalog;
pub mod damage;
pub mod ebay;
pub mod filter;
pub mod fixture;
pub mod generic;
pub mod hardware;
pub mod models;
pub mod notify;
pub mod scheduler;
pub mod scoring;
pub mod settings;

use filter::Evaluator;
use generic::GenericEvaluator;
use hardware::HardwareEvaluator;

pub fn get_evaluator(name: &str) -> Box<dyn Evaluator> {
    match name {
        "hardware" => Box::new(HardwareEvaluator::new()),
        _ => Box::new(GenericEvaluator),
    }
}
