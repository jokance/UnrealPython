#pragma once

#include "HAL/CriticalSection.h"
#include "UObject/GCObject.h"

struct FUPyWrapperBase;
class FProperty;
class UStruct;

enum class EUPyWrappedInstanceKind : uint8
{
	Struct,
	Array,
	FixedArray,
	Set,
	Map,
	Delegate,
	MulticastDelegate,
};

/** Keeps Unreal references owned by live Python wrapper instances visible to UE GC. */
class FUPyReferenceCollector : public FGCObject
{
public:
	static FUPyReferenceCollector& Get();

	void AddWrappedInstance(FUPyWrapperBase* InInstance, EUPyWrappedInstanceKind InKind);
	void RemoveWrappedInstance(FUPyWrapperBase* InInstance);
	void Shutdown();

	//~ FGCObject interface
	virtual void AddReferencedObjects(FReferenceCollector& InCollector) override;
	virtual FString GetReferencerName() const override;

	static void AddReferencedObjectsFromStruct(FReferenceCollector& InCollector, const UStruct* InStruct, void* InStructAddr);
	static void AddReferencedObjectsFromProperty(FReferenceCollector& InCollector, const FProperty* InProp, void* InBaseAddr);

private:
	static void AddReferencedObjectsFromStructInternal(FReferenceCollector& InCollector, const UStruct* InStruct, void* InStructAddr, bool& OutValueChanged);
	static void AddReferencedObjectsFromPropertyInternal(FReferenceCollector& InCollector, const FProperty* InProp, void* InBaseAddr, bool& OutValueChanged);

	mutable FCriticalSection WrappedInstancesLock;
	TMap<FUPyWrapperBase*, EUPyWrappedInstanceKind> PythonWrappedInstances;
};
