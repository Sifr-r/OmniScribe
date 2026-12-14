/// Process settings, config update, and related domain enums matching OmniScribe API schemas.
library;

/// Pipeline processing strategy (grounded-only since Surya/hybrid retirement).
enum PipelineMode {
  grounded('grounded', 'Grounded VLM');

  const PipelineMode(this.value, [this.label = '']);
  final String value;
  final String label;

  static PipelineMode fromString(String? value) {
    if (value == null) return PipelineMode.grounded;
    for (final mode in PipelineMode.values) {
      if (mode.value == value) return mode;
    }
    return PipelineMode.grounded;
  }
}

/// Spellcheck dictionary modes.
enum SpellcheckMode {
  none('none', 'None'),
  enUS('en-US', 'English (US)'),
  ar('ar', 'Arabic'),
  de('de', 'German'),
  es('es', 'Spanish'),
  fr('fr', 'French');

  const SpellcheckMode(this.value, [this.label = '']);
  final String value;
  final String label;

  static SpellcheckMode fromString(String? value) {
    if (value == null) return SpellcheckMode.none;
    for (final mode in SpellcheckMode.values) {
      if (mode.value == value) return mode;
    }
    return SpellcheckMode.none;
  }
}

/// Document processor module names.
enum DocumentProcessorName {
  readingOrder('reading_order'),
  qualityAnalysis('quality_analysis'),
  structureAnalysis('structure_analysis'),
  sectionAnalysis('section_analysis'),
  layoutEnrichment('layout_enrichment'),
  tableExtraction('table_extraction');

  const DocumentProcessorName(this.value);
  final String value;

  static DocumentProcessorName fromString(String value) {
    for (final proc in DocumentProcessorName.values) {
      if (proc.value == value) return proc;
    }
    return DocumentProcessorName.readingOrder;
  }

  static DocumentProcessorName? tryFromString(String value) {
    for (final proc in DocumentProcessorName.values) {
      if (proc.value == value) return proc;
    }
    return null;
  }
}

/// Document Processor descriptor
class DocumentProcessorInfo {
  final String id;
  final String label;
  final String description;

  const DocumentProcessorInfo({
    required this.id,
    required this.label,
    required this.description,
  });

  static const List<DocumentProcessorInfo> all = [
    DocumentProcessorInfo(
      id: 'reading_order',
      label: 'Reading Order',
      description:
          'Determines the natural human reading sequence across multiple columns and blocks.',
    ),
    DocumentProcessorInfo(
      id: 'quality_analysis',
      label: 'Quality Analysis',
      description:
          'Scores block clarity, contrast, and OCR character-level confidence.',
    ),
    DocumentProcessorInfo(
      id: 'structure_analysis',
      label: 'Structure Analysis',
      description:
          'Detects hierarchical document structure: headers, footers, body, lists.',
    ),
    DocumentProcessorInfo(
      id: 'section_analysis',
      label: 'Section Analysis',
      description:
          'Segments text into coherent semantic sections and chapter boundaries.',
    ),
    DocumentProcessorInfo(
      id: 'layout_enrichment',
      label: 'Layout Enrichment',
      description:
          'Enriches bounding boxes with semantic typography and alignment metadata.',
    ),
    DocumentProcessorInfo(
      id: 'table_extraction',
      label: 'Table Extraction',
      description:
          'Extracts structured table grids and cell relations into clean Markdown/JSON.',
    ),
  ];
}

/// Full runtime settings for grounded OCR processing requests.
class ProcessSettings {
  const ProcessSettings({
    this.apiBase = 'http://localhost:1234/v1',
    this.apiKey = '',
    this.model = 'datalab-to/chandra-ocr-2',
    this.pipelineMode = PipelineMode.grounded,
    this.groundedProfile,
    this.dpi = 192,
    this.concurrency = 3,
    this.pages,
    this.maxImageDim = 1024,
    this.spellcheck = SpellcheckMode.none,
    this.crossPage = false,
    this.preprocessPages = false,
    this.orientationDetection = false,
    this.deskew = false,
    this.denoise = false,
    this.normalizeContrast = false,
    this.cropCleanup = false,
    this.handwritingHint,
    this.confidenceThreshold,
    this.documentProcessors = const [],
    this.chunkPages,
    this.qualityLoopEnabled,
    this.qualityTarget,
    this.qualityMaxRetries,
    this.useAsync = false,
    this.textLayerRecall = true,
  });

  final String apiBase;
  final String apiKey;
  final String model;
  final PipelineMode pipelineMode;
  final String? groundedProfile;
  final int dpi;
  final int concurrency;
  final String? pages;
  final int maxImageDim;
  final SpellcheckMode spellcheck;
  final bool crossPage;
  final bool preprocessPages;
  final bool orientationDetection;
  final bool deskew;
  final bool denoise;
  final bool normalizeContrast;
  final bool cropCleanup;
  final bool? handwritingHint;
  final double? confidenceThreshold;
  final List<DocumentProcessorName> documentProcessors;
  final int? chunkPages;
  final bool? qualityLoopEnabled;
  final double? qualityTarget;
  final int? qualityMaxRetries;
  final bool useAsync;
  final bool textLayerRecall;

  bool get qualityRepairEnabled => qualityLoopEnabled ?? true;
  int get maxRetries => qualityMaxRetries ?? 2;

  factory ProcessSettings.defaultSettings({
    String apiBase = 'http://localhost:1234/v1',
    String apiKey = '',
    String model = 'datalab-to/chandra-ocr-2',
  }) {
    return ProcessSettings(
      apiBase: apiBase,
      apiKey: apiKey,
      model: model,
      pipelineMode: PipelineMode.grounded,
      dpi: 192,
      concurrency: 3,
      maxImageDim: 1024,
      spellcheck: SpellcheckMode.none,
      crossPage: false,
      preprocessPages: false,
      orientationDetection: false,
      deskew: false,
      denoise: false,
      normalizeContrast: false,
      cropCleanup: false,
      documentProcessors: const [],
      qualityLoopEnabled: true,
      qualityTarget: 0.85,
      qualityMaxRetries: 2,
      useAsync: false,
      textLayerRecall: true,
    );
  }

  ProcessSettings copyWith({
    String? apiBase,
    String? apiKey,
    String? model,
    PipelineMode? pipelineMode,
    String? groundedProfile,
    bool clearGroundedProfile = false,
    int? dpi,
    int? concurrency,
    String? pages,
    int? maxImageDim,
    SpellcheckMode? spellcheck,
    bool? crossPage,
    bool? preprocessPages,
    bool? orientationDetection,
    bool? deskew,
    bool? denoise,
    bool? normalizeContrast,
    bool? cropCleanup,
    bool? handwritingHint,
    double? confidenceThreshold,
    List<DocumentProcessorName>? documentProcessors,
    int? chunkPages,
    bool? qualityLoopEnabled,
    bool? qualityRepairEnabled,
    double? qualityTarget,
    int? qualityMaxRetries,
    int? maxRetries,
    bool? useAsync,
    bool? textLayerRecall,
  }) {
    return ProcessSettings(
      apiBase: apiBase ?? this.apiBase,
      apiKey: apiKey ?? this.apiKey,
      model: model ?? this.model,
      pipelineMode: pipelineMode ?? this.pipelineMode,
      groundedProfile: clearGroundedProfile
          ? null
          : (groundedProfile ?? this.groundedProfile),
      dpi: dpi ?? this.dpi,
      concurrency: concurrency ?? this.concurrency,
      pages: pages ?? this.pages,
      maxImageDim: maxImageDim ?? this.maxImageDim,
      spellcheck: spellcheck ?? this.spellcheck,
      crossPage: crossPage ?? this.crossPage,
      preprocessPages: preprocessPages ?? this.preprocessPages,
      orientationDetection: orientationDetection ?? this.orientationDetection,
      deskew: deskew ?? this.deskew,
      denoise: denoise ?? this.denoise,
      normalizeContrast: normalizeContrast ?? this.normalizeContrast,
      cropCleanup: cropCleanup ?? this.cropCleanup,
      handwritingHint: handwritingHint ?? this.handwritingHint,
      confidenceThreshold: confidenceThreshold ?? this.confidenceThreshold,
      documentProcessors: documentProcessors ?? this.documentProcessors,
      chunkPages: chunkPages ?? this.chunkPages,
      qualityLoopEnabled: qualityRepairEnabled ??
          (qualityLoopEnabled ?? this.qualityLoopEnabled),
      qualityTarget: qualityTarget ?? this.qualityTarget,
      qualityMaxRetries:
          maxRetries ?? (qualityMaxRetries ?? this.qualityMaxRetries),
      useAsync: useAsync ?? this.useAsync,
      textLayerRecall: textLayerRecall ?? this.textLayerRecall,
    );
  }

  factory ProcessSettings.fromJson(Map<String, dynamic> json) {
    final procsRaw = json['document_processors'];
    final procs = <DocumentProcessorName>[];
    if (procsRaw is List) {
      for (final item in procsRaw) {
        final parsed = DocumentProcessorName.tryFromString(item.toString());
        if (parsed != null) procs.add(parsed);
      }
    }

    return ProcessSettings(
      apiBase: json['api_base']?.toString() ?? 'http://localhost:1234/v1',
      apiKey: json['api_key']?.toString() ?? '',
      model: json['model']?.toString() ?? 'datalab-to/chandra-ocr-2',
      pipelineMode: PipelineMode.fromString(json['pipeline_mode']?.toString()),
      groundedProfile: json['grounded_profile']?.toString(),
      dpi: (json['dpi'] as num?)?.toInt() ?? 192,
      concurrency: (json['concurrency'] as num?)?.toInt() ?? 3,
      pages: json['pages']?.toString(),
      maxImageDim: (json['max_image_dim'] as num?)?.toInt() ?? 1024,
      spellcheck: SpellcheckMode.fromString(json['spellcheck']?.toString()),
      crossPage: json['cross_page'] as bool? ?? false,
      preprocessPages: json['preprocess_pages'] as bool? ?? false,
      orientationDetection: json['orientation_detection'] as bool? ?? false,
      deskew: json['deskew'] as bool? ?? false,
      denoise: json['denoise'] as bool? ?? false,
      normalizeContrast: json['normalize_contrast'] as bool? ?? false,
      cropCleanup: json['crop_cleanup'] as bool? ?? false,
      handwritingHint: json['handwriting_hint'] as bool?,
      confidenceThreshold: (json['confidence_threshold'] as num?)?.toDouble(),
      documentProcessors: procs,
      chunkPages: (json['chunk_pages'] as num?)?.toInt(),
      qualityLoopEnabled: json['quality_loop_enabled'] as bool?,
      qualityTarget: (json['quality_target'] as num?)?.toDouble(),
      qualityMaxRetries: (json['quality_max_retries'] as num?)?.toInt(),
      useAsync: json['use_async'] as bool? ?? false,
      textLayerRecall: json['text_layer_recall'] as bool? ?? true,
    );
  }

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{
      'api_base': apiBase,
      'api_key': apiKey,
      'model': model,
      'pipeline_mode': pipelineMode.value,
      'dpi': dpi,
      'concurrency': concurrency,
      'max_image_dim': maxImageDim,
      'spellcheck': spellcheck.value,
      'cross_page': crossPage,
      'preprocess_pages': preprocessPages,
      'orientation_detection': orientationDetection,
      'deskew': deskew,
      'denoise': denoise,
      'normalize_contrast': normalizeContrast,
      'crop_cleanup': cropCleanup,
      'document_processors': documentProcessors.map((p) => p.value).toList(),
      'use_async': useAsync,
      'text_layer_recall': textLayerRecall,
    };
    if (groundedProfile != null && groundedProfile!.isNotEmpty) {
      map['grounded_profile'] = groundedProfile;
    }
    if (pages != null) map['pages'] = pages;
    if (handwritingHint != null) map['handwriting_hint'] = handwritingHint;
    if (confidenceThreshold != null) {
      map['confidence_threshold'] = confidenceThreshold;
    }
    if (chunkPages != null) map['chunk_pages'] = chunkPages;
    if (qualityLoopEnabled != null) {
      map['quality_loop_enabled'] = qualityLoopEnabled;
    }
    if (qualityTarget != null) map['quality_target'] = qualityTarget;
    if (qualityMaxRetries != null) {
      map['quality_max_retries'] = qualityMaxRetries;
    }
    return map;
  }
}
