
#pragma once

#include "Wrapper/UPyWrapperBase.h"
#include "UPyGeneratedEnum.generated.h"

extern PyTypeObject UPyUEnumDecoratorType;

void InitializeUPyUEnumDecorator(UPyGenUtil::FNativePythonModule& ModuleInfo);

PyObject* PyCallGenerateEnum(PyObject* InSelf, PyObject* InArgs, PyObject* InKwds);

/** An Unreal enum that was generated from a Python type */
UCLASS()
class UUPyGeneratedEnum final : public UEnum, public IUPythonResourceOwner
{
	GENERATED_BODY()

public:
	//~ UObject interface
	static void AddReferencedObjects(UObject* InThis, FReferenceCollector& Collector);
	virtual void BeginDestroy() override;
	virtual bool IsAsset() const override
	{
		return false;
	}

	//~ IPythonResourceOwner interface
	virtual void ReleasePythonResources() override;

	/** Unregister this type from FPyWrapperTypeRegistry */
	void UnregisterGeneratedType();

#if WITH_EDITOR
	/** Discard this enum, which a hot reload added before the reload of its module was rejected or failed: free its name and unregister its Python type */
	void DiscardForReload();
#endif

	/** Python type this enum was generated from */
	PyTypeObject* GetPythonType() const
	{
		return PyType.GetPtr();
	}

	/** Generate an Unreal enum from the given Python type */
	static UUPyGeneratedEnum* GenerateEnum(PyTypeObject* InPyType);

#if WITH_EDITOR
	/**
	 * Keep the enum that a hot reload re-created as InPyType, or reject the reload when its values changed: a hot reload never regenerates
	 * an enum that is in use. Returns null with a Python error set when the definition is invalid or the reload is rejected.
	 */
	static UUPyGeneratedEnum* RetainEnumForReload(PyTypeObject* InPyType, PyTypeObject* InReloadPreviousPyType);

	/**
	 * Whether a hot reload can add the enum for InPyType: it cannot when a generated enum already has its name, since generating it would
	 * replace that enum. Rejects the reload, with a Python error set, when it cannot.
	 */
	static bool CanAddEnumForReload(PyTypeObject* InPyType);
#endif

private:
	/** Definition data for an Unreal enum value generated from a Python type */
	struct FEnumValueDef
	{
		/** Index of the enum value as it was registered with us from the Python */
		int32 PyIndex = 0;

		/** Numeric value of the enum value */
		int64 Value = 0;

		/** Name of the enum value */
		FString Name;

		/** Documentation string of the enum value */
		FString DocString;

#if WITH_EDITOR
		/** Meta-data of the enum value, as it was defined in Python */
		TMap<FString, FString> MetaData;
#endif
	};

	/** Python type this enum was generated from */
	FUPyTypeObjectPtr PyType;

	/** Array of values generated for this enum */
	TArray<TSharedPtr<FEnumValueDef>> EnumValueDefs;

	/** Meta-data for this generated enum that is applied to the Python type */
	// FUPyWrapperEnumMetaData PyMetaData;

	TObjectPtr<UObjectRedirector> EnumRedirector;

	friend class FUPythonGeneratedEnumBuilder;
};

struct FUPyUEnumDecorator
{
	/** Common Python Object */
	PyObject_HEAD
	
	static FUPyUEnumDecorator* New(PyTypeObject* InType, PyObject* InArgs, PyObject* InKwds);
	
	static void Dealloc(FUPyUEnumDecorator* InSelf);
	
	static int Init(FUPyUEnumDecorator* InSelf, PyObject* InArgs, PyObject* InKwds);
	
	static void Deinit(FUPyUEnumDecorator* InSelf);
	
	static PyObject* Call(FUPyUEnumDecorator* InSelf, PyObject* InArgs, PyObject* InKwds);
};
