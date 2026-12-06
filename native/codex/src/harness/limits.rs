//! Reserve shared actor/child decision and compaction slots, excluding private Guardian review.
use super::*;
use pyo3::prelude::*;
use std::sync::atomic::{AtomicBool, Ordering};

#[derive(Clone)]
pub(crate) struct Budget {
    counter: Arc<Py<PyAny>>,
    maximum: u64,
}

impl std::fmt::Debug for Budget {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Budget")
    }
}

impl Budget {
    pub fn from_python(counter: Bound<'_, PyAny>) -> PyResult<Self> {
        let maximum = counter.getattr("maximum")?.extract::<u64>()?;
        Ok(Self {
            counter: Arc::new(counter.unbind()),
            maximum,
        })
    }

    fn reserve(&self) -> bool {
        // The same SDK-owned lock protects workflow and native-child admissions.
        // Python failures deny dispatch; no fallback allowance is created.
        Python::attach(|py| {
            self.counter
                .bind(py)
                .call_method0("reserve")?
                .extract::<bool>()
        })
        .unwrap_or(false)
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Options {
    max_steps: u64,
}

#[derive(Debug)]
pub(super) struct Limits {
    budget: Mutex<Option<Budget>>,
    denied: AtomicBool,
    maximum: u64,
}

impl Limits {
    pub fn new(options: &Options) -> Self {
        Self {
            budget: Mutex::new(None),
            denied: AtomicBool::new(false),
            maximum: options.max_steps,
        }
    }

    pub fn bind(&self, budget: Option<Budget>) -> Result<()> {
        let budget = budget
            .ok_or_else(|| RunFailure::new("invalid_input", "run limits require a bound budget"))?;
        ensure!(
            self.maximum == budget.maximum,
            "bound budget does not match the session limit"
        );
        *self
            .budget
            .lock()
            .map_err(|_| anyhow::anyhow!("budget lock failed"))? = Some(budget);
        self.denied.store(false, Ordering::Release);
        Ok(())
    }

    pub fn denied(&self) -> bool {
        self.denied.load(Ordering::Acquire)
    }
}

impl ModelRequestContributor for Limits {
    fn budget_exhausted<'a>(&'a self, _thread_id: &'a str) -> ExtensionFuture<'a, bool> {
        Box::pin(async move {
            // Stock stream retries re-enter this check and reserve another step.
            // Lower HTTP retries are disabled; an uncertain attempt still counts.
            let allowed = self
                .budget
                .lock()
                .ok()
                .and_then(|budget| budget.as_ref().map(Budget::reserve))
                .unwrap_or(false);
            if !allowed {
                self.denied.store(true, Ordering::Release);
            }
            !allowed
        })
    }

    fn request(&self, _input: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        None
    }
}
